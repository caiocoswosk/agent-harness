#!/usr/bin/env python3
"""
Unit tests for Harness v2 security gates (T46):
  1. Committed + uncommitted owned_paths boundary checks (verify/complete/merge/audit)
  2. Tree-bound HMAC-SHA256 receipts, locked verify CWD, privilege tokens
  3. Single-pass git audit (spoofed merges, short exemptions, direct guarded commits)
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core import security as sec  # noqa: E402
from agent_harness.core.ports import VerificationReceipt  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: pathlib.Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise AssertionError(f"git {args} failed: {res.stderr}")
    return res.stdout.strip()


def write(root: pathlib.Path, rel: str, content: str = "x\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


@unittest.skipUnless(shutil.which("git"), "git required")
class GitFixture(unittest.TestCase):
    OWNED = ["src/feature/**", "tests/feature_test.py"]

    def setUp(self) -> None:
        for k, v in GIT_ENV.items():
            os.environ.setdefault(k, v)
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name).resolve() / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        write(self.repo, "README.md")
        write(self.repo, "src/core.py")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.gov = {**GOV, "audit_since": self.base}
        self.wt = pathlib.Path(self._tmp.name).resolve() / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "task/t99", str(self.wt))
        self.key = sec.load_or_create_secret(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def commit_in_wt(self, rel: str, content: str = "y\n", msg: str = "work") -> None:
        write(self.wt, rel, content)
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", msg)

    def make_receipt(self, **kw) -> VerificationReceipt:
        return sec.build_receipt(task_id="T99", agent_id="a", attempt=1, worktree=self.wt,
                                 commands=["true"], exit_codes=[0], key=self.key, **kw)


class BoundaryTests(GitFixture):
    def test_committed_out_of_bounds_detected(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        self.commit_in_wt("src/core.py", "evil\n")
        report = sec.check_owned_boundaries(self.wt, self.OWNED, "main")
        self.assertTrue(report.clean_worktree)
        self.assertEqual(report.committed_violations, ("src/core.py",))
        self.assertFalse(report.ok)

    def test_uncommitted_and_untracked_detected(self) -> None:
        write(self.wt, "src/other/new.py")
        report = sec.check_owned_boundaries(self.wt, self.OWNED, "main")
        self.assertIn("src/other/new.py", report.uncommitted_violations)

    def test_rename_from_unowned_counts_both_paths(self) -> None:
        (self.wt / "src/feature").mkdir(parents=True)
        git(self.wt, "mv", "src/core.py", "src/feature/core.py")
        git(self.wt, "commit", "-q", "-m", "mv")
        report = sec.check_owned_boundaries(self.wt, self.OWNED, "main")
        self.assertIn("src/core.py", report.committed_violations)

    def test_gate_verify_rejects_committed_out_of_bounds(self) -> None:
        self.commit_in_wt("README.md", "hijack\n")
        with self.assertRaises(sec.SecurityViolation) as ctx:
            sec.gate_verify(self.wt, self.OWNED, expected_branch="task/t99")
        self.assertEqual(ctx.exception.code, "OUT_OF_BOUNDS")

    def test_gate_verify_requires_clean_worktree(self) -> None:
        write(self.wt, "src/feature/a.py")
        with self.assertRaises(sec.SecurityViolation) as ctx:
            sec.gate_verify(self.wt, self.OWNED)
        self.assertEqual(ctx.exception.code, "DIRTY_WORKTREE")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "ok")
        self.assertEqual(sec.gate_verify(self.wt, self.OWNED, expected_branch="task/t99"), self.wt)

    def test_verify_cwd_locked(self) -> None:
        with self.assertRaises(sec.SecurityViolation) as ctx:
            sec.lock_verify_cwd(self.wt, self.repo)
        self.assertEqual(ctx.exception.code, "CWD_LOCKED")
        (self.wt / "src").mkdir(exist_ok=True)
        with self.assertRaises(sec.SecurityViolation):
            sec.lock_verify_cwd(self.wt / "src")
        with self.assertRaises(sec.SecurityViolation):
            sec.lock_verify_cwd(self.wt, expected_branch="task/t01")
        self.assertEqual(sec.lock_verify_cwd(self.wt, str(self.wt)), self.wt)

    def test_complete_and_merge_reject_out_of_bounds(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        self.commit_in_wt("src/core.py", "evil\n")
        receipt = self.make_receipt()  # even a validly signed receipt cannot launder OOB files
        with self.assertRaises(sec.SecurityViolation) as c1:
            sec.gate_complete(self.wt, self.OWNED, receipt, key=self.key, task_id="T99")
        self.assertEqual(c1.exception.code, "OUT_OF_BOUNDS")
        with self.assertRaises(sec.SecurityViolation) as c2:
            sec.gate_merge(self.repo, "task/t99", self.OWNED, receipt, key=self.key, task_id="T99")
        self.assertEqual(c2.exception.code, "OUT_OF_BOUNDS")
        findings = sec.audit_task_branch(self.repo, "T99", self.OWNED)
        self.assertEqual(findings[0].code, "branch_out_of_bounds")


class ReceiptTests(GitFixture):
    def test_secret_location_and_mode(self) -> None:
        path = sec.secret_path(self.wt)
        self.assertEqual(path, (self.repo / ".git" / "harness" / "secret").resolve())
        self.assertFalse(str(path).startswith(str(self.wt)))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(sec.load_or_create_secret(self.wt), self.key)
        path.chmod(0o644)
        with self.assertRaises(sec.SecurityViolation):
            sec.load_or_create_secret(self.repo)

    def test_valid_receipt_passes_complete_and_merge(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        receipt = self.make_receipt()
        self.assertEqual(receipt.tree_sha, git(self.wt, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(receipt.head_sha, git(self.wt, "rev-parse", "HEAD"))
        sec.gate_complete(self.wt, self.OWNED, receipt.to_dict(), key=self.key, task_id="T99",
                          expected_commands=["true"], agent_id="a", attempt=1)
        token = sec.sign_privilege_token("merge", "T99", self.key)
        head, _ = sec.gate_merge(self.repo, "task/t99", self.OWNED, receipt, key=self.key, task_id="T99",
                                 token=token, require_token=True)
        self.assertEqual(head, receipt.head_sha)

    def test_commit_after_verify_invalidates(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        receipt = self.make_receipt()
        self.commit_in_wt("src/feature/b.py")
        with self.assertRaises(sec.SecurityViolation) as ctx:
            sec.gate_complete(self.wt, self.OWNED, receipt, key=self.key, task_id="T99")
        self.assertIn("HEAD_MOVED", ctx.exception.message)
        with self.assertRaises(sec.SecurityViolation):
            sec.gate_merge(self.repo, "task/t99", self.OWNED, receipt, key=self.key, task_id="T99")

    def test_uncommitted_modification_after_verify_invalidates(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        receipt = self.make_receipt()
        write(self.wt, "src/feature/a.py", "changed\n")
        with self.assertRaises(sec.SecurityViolation) as ctx:
            sec.gate_complete(self.wt, self.OWNED, receipt, key=self.key, task_id="T99")
        self.assertEqual(ctx.exception.code, "DIRTY_WORKTREE")

    def test_amend_with_same_parent_detected_via_tree(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        receipt = self.make_receipt()
        problems = sec.validate_receipt(receipt, key=self.key, task_id="T99",
                                        current_head=receipt.head_sha, current_tree="0" * 40)
        self.assertTrue(any(p.startswith("TREE_MOVED") for p in problems))

    def test_forged_sha256_receipt_rejected(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        head, tree = sec.head_and_tree(self.wt)
        body = VerificationReceipt(task_id="T99", agent_id="a", attempt=1, verified_at="2026-01-01T00:00:00Z",
                                   head_sha=head, tree_sha=tree, commands=("true",), passed=True,
                                   exit_codes=(0,)).to_dict()
        body.pop("hmac_sha256")
        body["hmac_sha256"] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        problems = sec.validate_receipt(body, key=self.key, task_id="T99", current_head=head, current_tree=tree)
        self.assertTrue(problems and problems[0].startswith("HMAC_INVALID"))
        forged = sec.sign_receipt(VerificationReceipt.from_dict(body), b"attacker-guess-" * 4)
        with self.assertRaises(sec.SecurityViolation):
            sec.gate_complete(self.wt, self.OWNED, forged, key=self.key, task_id="T99")

    def test_tampered_fields_rejected(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        failing = sec.build_receipt(task_id="T99", agent_id="a", attempt=1, worktree=self.wt,
                                    commands=["false"], exit_codes=[1], key=self.key)
        self.assertFalse(failing.passed)
        tampered = failing.to_dict()
        tampered["passed"] = True
        tampered["exit_codes"] = [0]
        head, tree = sec.head_and_tree(self.wt)
        problems = sec.validate_receipt(tampered, key=self.key, task_id="T99", current_head=head, current_tree=tree)
        self.assertTrue(problems[0].startswith("HMAC_INVALID"))
        problems = sec.validate_receipt(failing, key=self.key, task_id="T99", current_head=head, current_tree=tree)
        self.assertTrue(any(p.startswith("NOT_PASSED") for p in problems))
        self.assertTrue(sec.validate_receipt(self.make_receipt(), key=self.key, task_id="T01",
                                             current_head=head, current_tree=tree))

    def test_privilege_tokens(self) -> None:
        for action in ("merge", "unblock", "fail_force"):
            tok = sec.sign_privilege_token(action, "T99", self.key, issued_at=1000, ttl_seconds=60)
            self.assertEqual(sec.verify_privilege_token(tok, action, "T99", self.key, now=1030)["act"], action)
        tok = sec.sign_privilege_token("merge", "T99", self.key, issued_at=1000, ttl_seconds=60)
        cases = [
            (lambda: sec.verify_privilege_token(tok, "merge", "T99", self.key, now=2000), "TOKEN_EXPIRED"),
            (lambda: sec.verify_privilege_token(tok, "unblock", "T99", self.key, now=1001), "TOKEN_SCOPE"),
            (lambda: sec.verify_privilege_token(tok, "merge", "T01", self.key, now=1001), "TOKEN_SCOPE"),
            (lambda: sec.verify_privilege_token(tok, "merge", "T99", b"k" * 64, now=1001), "TOKEN_FORGED"),
            (lambda: sec.verify_privilege_token("garbage", "merge", "T99", self.key), "TOKEN_MALFORMED"),
            (lambda: sec.sign_privilege_token("rm-rf", "T99", self.key), "UNKNOWN_ACTION"),
        ]
        for fn, code in cases:
            with self.assertRaises(sec.SecurityViolation) as ctx:
                fn()
            self.assertEqual(ctx.exception.code, code)


GOV = {
    "protected_branch": "main",
    "guarded_paths": ["src/**", ".harness/cli.py"],
    "orchestrator_paths": [".harness/state.json", "docs/plans/**"],
    "exemptions": [],
}


class CountingGit:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, cwd, *args):
        self.calls.append(args)
        return sec.run_git(cwd, *args)


class AuditTests(GitFixture):
    def merge_task(self, branch: str, subject: str, trailer: str | None) -> str:
        msg = subject + (f"\n\nHarness-Task: {trailer}\n" if trailer else "")
        git(self.repo, "merge", "--no-ff", "-q", branch, "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def tasks(self, **overrides):
        base = {"T99": {"status": "done", "merge_commit": "", "owned_paths": self.OWNED},
                "T98": {"status": "done", "merge_commit": "", "owned_paths": ["docs/x.md"]}}
        for k, v in overrides.items():
            base[k].update(v)
        return base

    def test_clean_merge_single_git_log(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        sha = self.merge_task("task/t99", "Merge task/t99: feature", "T99")
        counter = CountingGit()
        findings = sec.audit_history(self.repo, self.gov, self.tasks(T99={"merge_commit": sha}), git=counter)
        self.assertEqual(findings, [])
        self.assertEqual(len(counter.calls), 1)
        self.assertEqual(counter.calls[0][0], "log")
        self.assertIn("--first-parent", counter.calls[0])
        self.assertIn("--name-only", counter.calls[0])

    def test_single_pass_scales(self) -> None:
        for i in range(15):
            write(self.repo, f"docs/n{i}.md")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "-m", f"doc {i}")
        counter = CountingGit()
        self.assertEqual(sec.audit_history(self.repo, self.gov, self.tasks(), git=counter), [])
        self.assertEqual(len(counter.calls), 1)

    def test_direct_guarded_commit(self) -> None:
        write(self.repo, "src/core.py", "direct\n")
        write(self.repo, ".harness/state.json", "{}")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "sneaky")
        findings = sec.audit_history(self.repo, self.gov, self.tasks())
        self.assertEqual([f.code for f in findings], ["direct_commit"])
        self.assertEqual(findings[0].paths, ("src/core.py",))

    def test_short_exemption_prefix_rejected(self) -> None:
        write(self.repo, "src/core.py", "direct\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "sneaky")
        sha = git(self.repo, "rev-parse", "HEAD")
        gov = {**self.gov, "exemptions": [{"commit": sha[:4], "task": "T01"}, {"commit": "", "task": "T02"}]}
        codes = sorted(f.code for f in sec.audit_history(self.repo, gov, self.tasks()))
        self.assertEqual(codes, ["direct_commit", "invalid_exemption", "invalid_exemption"])
        gov_ok = {**self.gov, "exemptions": [{"commit": sha[:7], "task": "T01"}]}
        self.assertEqual(sec.audit_history(self.repo, gov_ok, self.tasks()), [])

    def test_spoofed_merge_subject_without_trailer(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "rogue")
        write(self.repo, "src/core.py", "rogue\n")
        git(self.repo, "commit", "-qam", "rogue")
        git(self.repo, "checkout", "-q", "main")
        self.merge_task("rogue", "Merge task/t99: looks legit", None)
        codes = [f.code for f in sec.audit_history(self.repo, self.gov, self.tasks())]
        self.assertIn("spoofed_merge", codes)

    def test_spoofed_subject_trailer_mismatch_and_merge_commit_mismatch(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        self.merge_task("task/t99", "Merge task/t99: x", "T98")
        codes = [f.code for f in sec.audit_history(self.repo, self.gov, self.tasks())]
        self.assertEqual(codes, ["spoofed_merge"])

    def test_merge_commit_correspondence_and_unfinished(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        self.merge_task("task/t99", "Merge task/t99: x", "T99")
        codes = sorted(f.code for f in sec.audit_history(
            self.repo, self.gov, self.tasks(T99={"merge_commit": "deadbeefcafe", "status": "in_progress"})))
        self.assertEqual(codes, ["merge_commit_mismatch", "merge_of_unfinished_task"])

    def test_merged_diff_out_of_bounds(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        self.commit_in_wt("src/core.py", "evil\n")
        sha = self.merge_task("task/t99", "Merge task/t99: x", "T99")
        findings = sec.audit_history(self.repo, self.gov, self.tasks(T99={"merge_commit": sha}))
        self.assertEqual([f.code for f in findings], ["merge_out_of_bounds"])
        self.assertEqual(findings[0].paths, ("src/core.py",))

    def test_unregistered_task_merge(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "task/t50")
        write(self.repo, "docs/a.md")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "a")
        git(self.repo, "checkout", "-q", "main")
        self.merge_task("task/t50", "Merge task/t50: x", None)
        self.assertEqual([f.code for f in sec.audit_history(self.repo, self.gov, self.tasks())], ["untracked_merge"])

    def test_legacy_mode_without_trailers(self) -> None:
        self.commit_in_wt("src/feature/a.py")
        sha = self.merge_task("task/t99", "Merge task/t99: x", None)
        self.assertEqual(sec.audit_history(self.repo, self.gov, self.tasks(T99={"merge_commit": sha}),
                                           require_trailers=False), [])


class GuardCommitTests(unittest.TestCase):
    def test_block_and_audited_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events = pathlib.Path(tmp) / "harness" / "events.jsonl"
            allowed, bad = sec.guard_direct_commit(["src/a.py", "docs/plans/x.md"], GOV, env={}, events_path=events)
            self.assertFalse(allowed)
            self.assertEqual(bad, ["src/a.py"])
            self.assertFalse(events.exists())
            allowed, _ = sec.guard_direct_commit(["src/a.py"], GOV, env={"HARNESS_ALLOW_DIRECT_COMMIT": "1"},
                                                 events_path=events, branch="main", actor="ci")
            self.assertTrue(allowed)
            event = json.loads(events.read_text().splitlines()[-1])
            self.assertEqual(event["event"], "direct_commit_bypass")
            self.assertEqual(event["files"], ["src/a.py"])
            with self.assertRaises(sec.SecurityViolation):
                sec.guard_direct_commit(["src/a.py"], GOV, env={"HARNESS_ALLOW_DIRECT_COMMIT": "1"})
            self.assertEqual(sec.guard_direct_commit(["README.md"], GOV, env={}), (True, []))


if __name__ == "__main__":
    unittest.main()
