#!/usr/bin/env python3
"""
Unit/integration tests for T44:
  1. MarkdownBoardProvider CRUD + lossless legacy tasks.json/state.json import.
  2. GitBranchLeaseCoordinator multi-machine claims against a shared bare origin,
     verified-vs-merged dependency gating via Git trailers, and non-destructive
     escalation.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core.ports import (  # noqa: E402
    LeaseConflictError,
    LeaseCoordinator,
    TaskBoardProvider,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.providers.git_branch_lease import (  # noqa: E402
    GitBranchLeaseCoordinator,
    parse_trailers,
    task_branch,
)
from agent_harness.providers.markdown_board import (  # noqa: E402
    MarkdownBoardProvider,
    legacy_task_to_spec,
    parse_task_markdown,
    serialize_task_markdown,
)
from agent_harness.providers.registry import PluginRegistry  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: pathlib.Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(GIT_ENV)
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


class _Clock:
    def __init__(self) -> None:
        self.now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += dt.timedelta(seconds=seconds)


def _receipt(task_id: str, tree: str = "a" * 40) -> VerificationReceipt:
    return VerificationReceipt(
        task_id=task_id, agent_id="a", attempt=1, verified_at="2026-01-01T12:00:00Z",
        head_sha="b" * 40, tree_sha=tree, commands=("true",), passed=True,
        exit_codes=(0,), hmac_sha256="c" * 64,
    )


# ---------------------------------------------------------------------------
# MarkdownBoardProvider
# ---------------------------------------------------------------------------


class MarkdownBoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.board = MarkdownBoardProvider(self.root / "docs" / "tasks", create_dir=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _spec(self, task_id: str = "T1", **kw: object) -> TaskSpec:
        base = dict(
            id=task_id, title="Tricky: title # with 'quotes' and \"dq\"", phase="phase-9",
            kind="feature", capability="L4", depends_on=("T0",),
            owned_paths=("src/*.ts", ".harness/**"), readonly_paths=("docs/x.md",),
            exclusive_resources=("db",), verify_commands=("npm test -- --run", "echo 'a: b'"),
            dod=("Item one: done", "- dash start", ""), request="começar com: acentos",
            plan_doc="docs/plans/p.md", body="# Heading\n\nBody with --- inside\n\n---\nend",
            metadata={"legacy_models": {"a": "x 1.0"}, "flag": True, "n": 3, "none": None},
        )
        base.update(kw)
        return TaskSpec(**base)  # type: ignore[arg-type]

    def test_protocol_conformance(self) -> None:
        self.assertIsInstance(self.board, TaskBoardProvider)

    def test_serialize_parse_roundtrip_is_lossless_and_deterministic(self) -> None:
        spec = self._spec()
        text = serialize_task_markdown(spec)
        self.assertTrue(text.startswith("---\n"))
        parsed = parse_task_markdown(text)
        self.assertEqual(parsed.to_dict(), spec.to_dict())
        self.assertEqual(serialize_task_markdown(parsed), text)

    def test_crud(self) -> None:
        self.assertEqual(self.board.list_tasks(), [])
        self.assertIsNone(self.board.get_task("T1"))
        self.board.save_task(self._spec("T10"))
        self.board.save_task(self._spec("T2"))
        self.assertTrue((self.board.tasks_dir / "T2.md").is_file())
        self.assertEqual([t.id for t in self.board.list_tasks()], ["T2", "T10"])
        updated = self.board.update_status("T2", TaskStatus.MERGED, merge_commit="d" * 40)
        self.assertEqual(updated.status, TaskStatus.MERGED)
        self.assertEqual(self.board.get_task("T2").merge_commit, "d" * 40)
        self.assertTrue(self.board.delete_task("T2"))
        self.assertFalse(self.board.delete_task("T2"))
        self.assertEqual([t.id for t in self.board.list_tasks()], ["T10"])

    def test_rejects_path_traversal_ids(self) -> None:
        with self.assertRaises(Exception):
            self.board.task_path("../evil")

    def test_import_legacy_tasks_json_losslessly(self) -> None:
        raw = {
            "project": "legacy-fixture",
            "schema_version": "1.0.0",
            "tasks": [
                {
                    "id": "L1", "phase": "phase-0", "title": "First: legacy task # one",
                    "kind": "feature", "effort": "low",
                    "models": {"claude_code": "haiku 5.5", "antigravity": "gemini 4 hydrogen"},
                    "depends_on": [], "owned_paths": ["src/a/**"], "readonly_paths": ["docs/x.md"],
                    "verify_commands": ["echo 'a: b'"], "dod": ["Item one: done"],
                    "custom_unknown_key": {"nested": [1, 2, 3]},
                },
                {
                    "id": "L2", "phase": "phase-1", "title": "Second legacy task",
                    "effort": "high",
                    "models": {"claude_code": "opus 5.5", "antigravity": "gemini 4 neon"},
                    "depends_on": ["L1"], "owned_paths": ["src/b/**", ".harness/**"],
                    "verify_commands": ["npm test -- --run"], "dod": ["Done", "- dash start"],
                },
                {"id": "L3", "title": "Minimal legacy task", "owned_paths": ["z/**"]},
            ],
        }
        state = {
            "tasks": {
                "L1": {"status": "done", "attempt": 2, "merge_commit": "f" * 40},
                "L2": {"status": "in_progress", "attempt": 1},
            }
        }
        tasks_json = self.root / "legacy-tasks.json"
        state_json = self.root / "legacy-state.json"
        tasks_json.write_text(json.dumps(raw), encoding="utf-8")
        state_json.write_text(json.dumps(state), encoding="utf-8")
        imported = self.board.import_legacy_json(tasks_json, state_json)
        self.assertEqual(len(imported), len(raw["tasks"]))
        self.assertEqual(
            {t.id: t for t in self.board.list_tasks()}["L1"].status, TaskStatus.MERGED
        )
        self.assertEqual(
            {t.id: t for t in self.board.list_tasks()}["L1"].merge_commit, "f" * 40
        )
        self.assertEqual(
            {t.id: t for t in self.board.list_tasks()}["L1"].metadata["custom_unknown_key"],
            {"nested": [1, 2, 3]},
        )
        by_id = {t.id: t for t in self.board.list_tasks()}
        for raw_task in raw["tasks"]:
            spec = by_id[raw_task["id"]]
            # Re-read from disk equals importer output (no lossy serialization).
            self.assertEqual(spec.to_dict(), next(i for i in imported if i.id == spec.id).to_dict())
            self.assertEqual(spec.title, raw_task["title"])
            for key in ("depends_on", "owned_paths", "readonly_paths", "verify_commands", "dod"):
                self.assertEqual(list(getattr(spec, key)), list(raw_task.get(key) or []), key)
            if "models" in raw_task:
                self.assertEqual(spec.metadata["legacy_models"], raw_task["models"])
            if "effort" in raw_task:
                self.assertEqual(spec.metadata["legacy_effort"], raw_task["effort"])

    def test_legacy_state_merge_maps_to_merged(self) -> None:
        spec = legacy_task_to_spec(
            {"id": "T5", "title": "x", "effort": "high", "custom": [1, 2]},
            {"status": "done", "merge_commit": "e" * 40, "attempt": 2},
        )
        self.assertEqual(spec.status, TaskStatus.MERGED)
        self.assertEqual(spec.capability, "L4")
        self.assertEqual(spec.metadata["custom"], [1, 2])
        self.assertEqual(spec.metadata["legacy_state"]["attempt"], 2)
        self.assertEqual(parse_task_markdown(serialize_task_markdown(spec)).to_dict(), spec.to_dict())

    def test_registry_resolves_markdown_scheme(self) -> None:
        board = PluginRegistry().create_board(f"markdown://{self.board.tasks_dir}")
        self.assertIsInstance(board, MarkdownBoardProvider)


# ---------------------------------------------------------------------------
# GitBranchLeaseCoordinator
# ---------------------------------------------------------------------------


class GitLeaseBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        git(self.root, "init", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        git(self.root, "init", "-b", "main", str(seed))
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        git(seed, "add", "README.md")
        git(seed, "commit", "-m", "seed")
        git(seed, "remote", "add", "origin", str(self.origin))
        git(seed, "push", "origin", "main")
        self.clock = _Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def clone(self, name: str) -> pathlib.Path:
        path = self.root / name
        git(self.root, "clone", "--quiet", str(self.origin), str(path))
        git(path, "config", "user.name", "test")
        git(path, "config", "user.email", "test@example.com")
        return path

    def coord(self, path: pathlib.Path, **kw: object) -> GitBranchLeaseCoordinator:
        return GitBranchLeaseCoordinator(path, clock=self.clock, **kw)  # type: ignore[arg-type]


class GitLeaseTests(GitLeaseBase):
    def test_protocol_conformance_and_registry(self) -> None:
        a = self.coord(self.clone("a"))
        self.assertIsInstance(a, LeaseCoordinator)
        created = PluginRegistry().create_coordinator("git://origin", root=a.repo_root)
        self.assertIsInstance(created, GitBranchLeaseCoordinator)

    def test_concurrent_claims_across_clones_single_winner(self) -> None:
        for round_no in range(3):
            task_id = f"T{round_no + 1}"
            machines = [self.coord(self.clone(f"m{round_no}_{i}")) for i in range(4)]
            barrier = threading.Barrier(len(machines))
            results: list[str] = []
            lock = threading.Lock()

            def run(idx: int, c: GitBranchLeaseCoordinator) -> None:
                barrier.wait()
                try:
                    c.claim(task_id, f"agent-{idx}")
                    outcome = f"win:{idx}"
                except LeaseConflictError:
                    outcome = "lose"
                with lock:
                    results.append(outcome)

            threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(machines)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            winners = [r for r in results if r.startswith("win")]
            self.assertEqual(len(winners), 1, results)
            winner_idx = int(winners[0].split(":")[1])
            # Every machine agrees on the winner via the remote branch.
            for c in machines:
                lease = c.get_lease(task_id)
                self.assertEqual(lease.agent_id, f"agent-{winner_idx}")
                self.assertEqual(lease.status, TaskStatus.IN_PROGRESS)
            remote_refs = git(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads/task/")
            self.assertIn(f"refs/heads/{task_branch(task_id)}", remote_refs)

    def test_sequential_conflict_heartbeat_and_reservation(self) -> None:
        a = self.coord(self.clone("a"))
        b = self.coord(self.clone("b"))
        r = a.reserve("T7", "agent-a", ttl_sec=60)
        self.assertEqual(r.status, TaskStatus.RESERVED)
        with self.assertRaises(LeaseConflictError):
            b.claim("T7", "agent-b")
        lease = a.claim("T7", "agent-a", ttl_sec=100)
        self.assertEqual(lease.status, TaskStatus.IN_PROGRESS)
        self.clock.advance(50)
        hb = a.heartbeat("T7", "agent-a", ttl_sec=100, increment_iteration=True, error_sig="E1")
        self.assertEqual(hb.iterations, 1)
        self.assertEqual(b.get_lease("T7").error_sigs, ("E1",))
        with self.assertRaises(LeaseConflictError):
            b.heartbeat("T7", "agent-b")
        # Expired reservation of another task can be taken over.
        a.reserve("T8", "agent-a", ttl_sec=10)
        self.clock.advance(11)
        self.assertEqual(b.claim("T8", "agent-b").agent_id, "agent-b")

    def test_offline_local_fallback(self) -> None:
        local = self.root / "solo"
        git(self.root, "init", "-b", "main", str(local))
        (local / "f").write_text("x", encoding="utf-8")
        git(local, "add", "f")
        git(local, "commit", "-m", "init")
        c = self.coord(local)
        self.assertFalse(c.online)
        c.claim("T1", "x")
        with self.assertRaises(LeaseConflictError):
            c.claim("T1", "y")
        self.assertEqual(c.get_lease("T1").agent_id, "x")
        lock_dir = c.git_common_dir / "harness"
        with c.merge_lock() as lock_path:
            self.assertTrue(lock_path.is_file())
            self.assertEqual(lock_path.parent, lock_dir)
        self.assertFalse((lock_dir / "merge.lock").exists())

    def test_verified_does_not_unlock_until_merge_trailers(self) -> None:
        a_path = self.clone("a")
        a = self.coord(a_path)
        b = self.coord(self.clone("b"))
        a.claim("T1", "agent-a")
        # Agent does real work on task/t1 in a worktree.
        wt = self.root / "wt"
        git(a_path, "worktree", "add", str(wt), task_branch("T1"))
        (wt / "feature.txt").write_text("feature\n", encoding="utf-8")
        git(wt, "add", "feature.txt")
        git(wt, "commit", "-m", "feat: work")
        a.heartbeat("T1", "agent-a")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        receipt = _receipt("T1", tree=git(wt, "rev-parse", "HEAD^{tree}"))
        a.mark_verified("T1", "agent-a", receipt)
        self.assertEqual(b.get_lease("T1").status, TaskStatus.VERIFIED)
        self.assertFalse(b.is_merged("T1"))
        self.assertFalse(b.dependencies_satisfied(["T1"]))
        with self.assertRaises(LeaseConflictError):
            b.claim("T1", "agent-b")

        merge_sha = a.merge_task("T1", title="Feature", capability="L4", receipt=receipt)
        self.assertEqual(git(self.origin, "rev-parse", "main"), merge_sha)
        self.assertTrue((a_path / "feature.txt").is_file())  # checked-out main synced
        self.assertEqual(git(a_path, "status", "--porcelain"), "")
        trailers = parse_trailers(git(self.origin, "log", "-1", "--format=%B", "main"))
        self.assertEqual(trailers["Harness-Task"], "T1")
        self.assertEqual(trailers["Harness-Capability"], "L4")
        self.assertEqual(trailers["Harness-Verified-Tree"], receipt.tree_sha)
        self.assertEqual(trailers["Harness-Receipt-HMAC"], receipt.hmac_sha256)

        # Fresh machine reconstructs completion statelessly from trailers.
        c = self.coord(self.clone("c"))
        self.assertTrue(c.is_merged("T1"))
        self.assertTrue(c.dependencies_satisfied(["T1"]))
        self.assertEqual(c.completed_tasks()["T1"]["merge_commit"], merge_sha)
        self.assertEqual(c.get_lease("T1").status, TaskStatus.MERGED)
        with self.assertRaises(LeaseConflictError):
            c.claim("T1", "agent-c")

    def test_escalation_preserves_prior_attempt_commits(self) -> None:
        a_path = self.clone("a")
        a = self.coord(a_path)
        b_path = self.clone("b")
        b = self.coord(b_path)
        a.claim("T3", "agent-a", ttl_sec=60)
        wt = self.root / "wt-a"
        git(a_path, "worktree", "add", str(wt), task_branch("T3"))
        (wt / "partial.txt").write_text("partial\n", encoding="utf-8")
        git(wt, "add", "partial.txt")
        git(wt, "commit", "-m", "wip: attempt 1")
        work_sha = git(wt, "rev-parse", "HEAD")
        a.heartbeat("T3", "agent-a", ttl_sec=60)  # publishes work to origin
        # Agent A goes silent; lease expires and is reaped.
        self.clock.advance(120)
        reaped = b.reap_stale()
        self.assertEqual([r.task_id for r in reaped], ["T3"])
        self.assertEqual(b.get_lease("T3").status, TaskStatus.FAILED)
        lease = b.claim("T3", "agent-b")
        self.assertEqual(lease.attempt, 2)
        git(b_path, "fetch", "origin")
        git(b_path, "merge-base", "--is-ancestor", work_sha, f"origin/{task_branch('T3')}")
        self.assertIn("partial.txt", git(b_path, "ls-tree", "--name-only", f"origin/{task_branch('T3')}"))

        # Explicit failure also preserves the branch and bumps the attempt.
        b.release("T3", "agent-b", status=TaskStatus.FAILED, reason="boom")
        self.assertEqual(a.claim("T3", "agent-a2").attempt, 3)
        git(a_path, "fetch", "origin")
        git(a_path, "merge-base", "--is-ancestor", work_sha, f"origin/{task_branch('T3')}")

    def test_release_without_preserve_work_deletes_local_and_remote_branch(self) -> None:
        a_path = self.clone("a")
        a = self.coord(a_path)
        a.claim("T9", "agent-a", ttl_sec=60)
        branch = task_branch("T9")
        self.assertIn(branch, git(self.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/task/"))
        self.assertTrue(git(a_path, "for-each-ref", "refs/heads/" + branch))
        a.release("T9", "agent-a", preserve_work=False)
        self.assertEqual(git(self.origin, "for-each-ref", "refs/heads/task/"), "")
        self.assertEqual(git(a_path, "for-each-ref", "refs/heads/" + branch), "")
        self.assertEqual(git(a_path, "for-each-ref", f"refs/remotes/origin/{branch}"), "")
        self.assertIsNone(self.coord(self.clone("b")).get_lease("T9"))

    def test_release_with_preserve_work_keeps_branches(self) -> None:
        a_path = self.clone("a")
        a = self.coord(a_path)
        a.claim("T10", "agent-a", ttl_sec=60)
        branch = task_branch("T10")
        a.release("T10", "agent-a", status=TaskStatus.FAILED, reason="x", preserve_work=True)
        self.assertIn(branch, git(self.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/task/"))
        self.assertTrue(git(a_path, "for-each-ref", "refs/heads/" + branch))
        self.assertEqual(a.get_lease("T10").status, TaskStatus.FAILED)

    def test_list_leases(self) -> None:
        a = self.coord(self.clone("a"))
        b = self.coord(self.clone("b"))
        a.claim("T1", "x")
        a.reserve("T2", "x")
        ids = sorted(lease.task_id for lease in b.list_leases())
        self.assertEqual(ids, ["T1", "T2"])

    def test_parse_trailers(self) -> None:
        msg = "Subject\n\nBody text: not trailer? yes\n\nHarness-Task: T9\nHarness-Capability: L2\n"
        self.assertEqual(parse_trailers(msg), {"Harness-Task": "T9", "Harness-Capability": "L2"})


if __name__ == "__main__":
    unittest.main()
