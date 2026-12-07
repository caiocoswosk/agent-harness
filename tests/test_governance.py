#!/usr/bin/env python3
"""
Governance tests for the harness CLI: add-task (work intake), merge, audit,
guard-commit and install-hooks. Every test runs in a throw-away git repository.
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

from agent_harness.bootstrap import TEMPLATES_DIR  # noqa: E402

CLI_CMD = [sys.executable, "-m", "agent_harness"]


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_STATE_DIR"}
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    if extra:
        env.update(extra)
    return env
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
PRE_COMMIT_TMPL = TEMPLATES_DIR / "githooks" / "pre-commit.tmpl"
os.environ.pop("HARNESS_STATE_DIR", None)  # tests resolve state dirs themselves


def state_dir_of(root: pathlib.Path) -> pathlib.Path:
    """Resolved runtime state dir (`<git-common-dir>/harness` for git roots, `<root>/.harness` otherwise)."""
    res = subprocess.run([*CLI_CMD, "--root", str(root), "state-dir"],
                         capture_output=True, text=True, env=_cli_env(), check=True)
    return pathlib.Path(res.stdout.strip())


def git(cwd: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)


class GovernanceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-gov-test-"))
        hdir = self.tmp / ".harness"
        hdir.mkdir(parents=True)
        (hdir / "routing.json").write_text(json.dumps(FIXTURE_ROUTING, indent=2), encoding="utf-8")
        tasks = {
            "project": "gov-test",
            "schema_version": "1.0.0",
            "tasks": [
                {
                    "id": "T01",
                    "phase": "phase-1",
                    "title": "Seed task",
                    "plan_doc": "docs/plans/p1.md",
                    "depends_on": [],
                    "effort": "low",
                    "models": {"claude_code": "haiku 5.5", "antigravity": "gemini 4 hydrogen"},
                    "owned_paths": ["src/seed/**"],
                    "readonly_paths": [],
                    "isolation": "auto",
                    "timeout_sec": 300,
                    "heartbeat_ttl_sec": 120,
                    "max_iterations": 5,
                    "max_attempts": 3,
                    "verify_commands": ["python3 -c \"print('ok')\""],
                    "dod": ["seed"],
                }
            ],
        }
        (hdir / "tasks.json").write_text(json.dumps(tasks, indent=2) + "\n", encoding="utf-8")
        governance = {
            "protected_branch": "main",
            "audit_since": None,
            "guarded_paths": ["src/**", "package.json", ".harness/cli.py"],
            "orchestrator_paths": [".harness/tasks.json", ".harness/state.json", ".harness/receipts/**", "docs/plans/**"],
            "exemptions": [],
        }
        (hdir / "governance.json").write_text(json.dumps(governance, indent=2) + "\n", encoding="utf-8")
        plans = self.tmp / "docs" / "plans"
        plans.mkdir(parents=True)
        (plans / "p1.md").write_text("# Phase 1\n\n## Task `T01` — Seed task\n\n- seed\n", encoding="utf-8")
        (self.tmp / ".gitignore").write_text(".harness/state.json\n.harness/STATUS.md\n.harness/events.jsonl\n.harness/receipts/\n.harness/.lock\n.worktrees/\n", encoding="utf-8")
        git(self.tmp, "init", "-q", "-b", "main")
        git(self.tmp, "config", "user.email", "test@example.com")
        git(self.tmp, "config", "user.name", "Harness Test")
        git(self.tmp, "config", "commit.gpgsign", "false")
        git(self.tmp, "add", "-A")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "init").returncode, 0)

    def tearDown(self) -> None:
        git(self.tmp, "worktree", "prune")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args: str, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*CLI_CMD, "--root", str(self.tmp), *args],
            capture_output=True,
            text=True,
            cwd=str(cwd or self.tmp),
            env=_cli_env(env),
        )

    def tasks(self) -> list[dict]:
        return json.loads((self.tmp / ".harness" / "tasks.json").read_text(encoding="utf-8"))["tasks"]

    def add_basic_task(self, *extra: str) -> dict:
        res = self.cli(
            "add-task", "--title", "Widget", "--plan-doc", "docs/plans/p1.md",
            "--owned", "src/widget/**", "--verify", "python3 -c \"import pathlib; assert pathlib.Path('src/widget/w.txt').exists()\"",
            "--dod", "widget exists", "--request", "please add a widget", *extra,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return json.loads(res.stdout)["task"]


class TestAddTask(GovernanceTestBase):
    def test_happy_path_registers_task_syncs_state_and_appends_stub(self) -> None:
        task = self.add_basic_task("--kind", "hotfix", "--effort", "high")
        self.assertEqual(task["id"], "T02")
        self.assertEqual(task["phase"], "phase-1")
        self.assertEqual(task["kind"], "hotfix")
        self.assertEqual(task["models"], {"claude_code": "opus 5.5", "antigravity": "gemini 4 neon"})
        self.assertEqual((task["timeout_sec"], task["max_iterations"]), (600, 8))
        self.assertEqual([t["id"] for t in self.tasks()], ["T01", "T02"])
        plan = (self.tmp / "docs/plans/p1.md").read_text(encoding="utf-8")
        self.assertIn("## Task `T02` — Widget", plan)
        self.assertIn("please add a widget", plan)
        state = json.loads((state_dir_of(self.tmp) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["tasks"]["T02"]["status"], "pending")
        self.assertIn("T02", (state_dir_of(self.tmp) / "STATUS.md").read_text(encoding="utf-8"))
        events = (state_dir_of(self.tmp) / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("TASK_REGISTERED", events)
        self.assertEqual(self.cli("validate-plan").returncode, 0)
        prompt = self.cli("dispatch-prompt", "T02", "--ecosystem", "claude_code")
        self.assertIn("hotfix", prompt.stdout)
        self.assertIn("please add a widget", prompt.stdout)

    def test_feature_defaults_and_existing_section_not_duplicated(self) -> None:
        plan_path = self.tmp / "docs/plans/p1.md"
        plan_path.write_text(plan_path.read_text(encoding="utf-8") + "\n## Task `T07` — Pre-written\n", encoding="utf-8")
        task = self.add_basic_task("--id", "T07", "--depends-on", "T01")
        self.assertEqual((task["kind"], task["effort"], task["timeout_sec"], task["max_iterations"]), ("feature", "medium", 900, 10))
        self.assertEqual(plan_path.read_text(encoding="utf-8").count("Task `T07`"), 1)
        self.assertEqual(self.add_basic_task("--depends-on", "T07")["id"], "T08")

    def test_validation_failure_rolls_back_everything(self) -> None:
        before_tasks = (self.tmp / ".harness/tasks.json").read_text(encoding="utf-8")
        before_plan = (self.tmp / "docs/plans/p1.md").read_text(encoding="utf-8")
        # Overlaps T01 owned_paths with no dependency -> invalid plan
        res = self.cli("add-task", "--title", "Bad", "--plan-doc", "docs/plans/p1.md", "--owned", "src/seed/x.ts",
                       "--verify", "true", "--dod", "x")
        self.assertEqual(res.returncode, 1)
        self.assertIn("overlapping owned_paths", res.stderr)
        res2 = self.cli("add-task", "--title", "Bad dep", "--plan-doc", "docs/plans/p1.md", "--owned", "src/z/**",
                        "--verify", "true", "--dod", "x", "--depends-on", "T99")
        self.assertEqual(res2.returncode, 1)
        self.assertEqual((self.tmp / ".harness/tasks.json").read_text(encoding="utf-8"), before_tasks)
        self.assertEqual((self.tmp / "docs/plans/p1.md").read_text(encoding="utf-8"), before_plan)
        self.assertFalse((state_dir_of(self.tmp) / "events.jsonl").exists())

    def test_dry_run_writes_nothing(self) -> None:
        before = (self.tmp / ".harness/tasks.json").read_text(encoding="utf-8")
        res = self.cli("add-task", "--title", "Dry", "--plan-doc", "docs/plans/p9.md", "--owned", "src/d/**",
                       "--verify", "true", "--dod", "x", "--dry-run")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(json.loads(res.stdout)["plan_stub_appended"])
        self.assertEqual((self.tmp / ".harness/tasks.json").read_text(encoding="utf-8"), before)
        self.assertFalse((self.tmp / "docs/plans/p9.md").exists())


class TestMergeAndAudit(GovernanceTestBase):
    def run_task_to_done(self) -> str:
        tid = self.add_basic_task()["id"]
        claim = self.cli("claim", tid, "--agent", "w1")
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt = self.tmp / json.loads(claim.stdout)["lease"]["worktree_path"]
        (wt / "src/widget").mkdir(parents=True)
        (wt / "src/widget/w.txt").write_text("w\n", encoding="utf-8")
        git(wt, "add", "src/widget/w.txt")
        self.assertEqual(git(wt, "commit", "-q", "-m", "feat: widget").returncode, 0)
        self.assertEqual(self.cli("verify", tid, "--agent", "w1").returncode, 0)
        comp = self.cli("complete", tid, "--agent", "w1", "--summary", "widget")
        self.assertEqual(comp.returncode, 0, msg=comp.stderr)
        return tid

    def test_merge_refused_when_task_not_done(self) -> None:
        tid = self.add_basic_task()["id"]
        self.assertEqual(self.cli("claim", tid, "--agent", "w1").returncode, 0)
        res = self.cli("merge", tid)
        self.assertEqual(res.returncode, 3)
        self.assertIn("not done", res.stderr)
        self.assertEqual(git(self.tmp, "rev-list", "--count", "HEAD").stdout.strip(), "1")

    def test_merge_refused_with_uncommitted_worktree_changes(self) -> None:
        tid = self.run_task_to_done()
        (self.tmp / ".worktrees" / tid / "src/widget/extra.txt").write_text("x", encoding="utf-8")
        res = self.cli("merge", tid)
        self.assertEqual(res.returncode, 2)
        self.assertIn("extra.txt", res.stderr)

    def test_merge_happy_path_then_audit_clean(self) -> None:
        tid = self.run_task_to_done()
        dry = self.cli("merge", tid, "--dry-run")
        self.assertEqual(dry.returncode, 0, msg=dry.stderr)
        res = self.cli("merge", tid, "--trailer", "Co-Authored-By: Bot <bot@example.com>")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        subject = git(self.tmp, "log", "-1", "--format=%s").stdout.strip()
        self.assertEqual(subject, "Merge task/t02: Widget")
        self.assertIn("Co-Authored-By: Bot", git(self.tmp, "log", "-1", "--format=%B").stdout)
        self.assertTrue((self.tmp / "src/widget/w.txt").exists())
        self.assertFalse((self.tmp / ".worktrees" / tid).exists())
        self.assertNotEqual(git(self.tmp, "rev-parse", "--verify", "--quiet", "refs/heads/task/t02").returncode, 0)
        state = json.loads((state_dir_of(self.tmp) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["tasks"][tid]["merge_commit"], data["merge_commit"])
        self.assertIn("TASK_MERGED", (state_dir_of(self.tmp) / "events.jsonl").read_text(encoding="utf-8"))
        audit = self.cli("audit", "--json")
        self.assertEqual(audit.returncode, 0, msg=audit.stdout)
        self.assertTrue(json.loads(audit.stdout)["clean"])

    def test_audit_flags_direct_commit_and_untracked_merge_and_honours_exemptions(self) -> None:
        self.assertEqual(self.cli("audit").returncode, 0)
        (self.tmp / "src").mkdir()
        (self.tmp / "src/direct.ts").write_text("x\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-q", "-m", "direct change")
        direct_sha = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        git(self.tmp, "checkout", "-q", "-b", "fix/side")
        # v2 audit (T46): non-task merges are findings only when they bring guarded paths in
        (self.tmp / "src/side.ts").write_text("side\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-q", "-m", "side work")
        git(self.tmp, "checkout", "-q", "main")
        git(self.tmp, "merge", "-q", "--no-ff", "fix/side", "-m", "Merge fix/side")
        merge_sha = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        # orchestrator-owned and empty commits never produce findings
        (self.tmp / "docs/plans/p1.md").write_text("# Phase 1\n\n## Task `T01` — Seed task\n\nedited\n", encoding="utf-8")
        git(self.tmp, "commit", "-q", "-am", "chore(plan): edit")
        git(self.tmp, "commit", "-q", "--allow-empty", "-m", "empty")

        res = self.cli("audit", "--json")
        self.assertEqual(res.returncode, 1)
        findings = json.loads(res.stdout)["findings"]
        types = sorted(f["type"] for f in findings)
        self.assertEqual(types, ["direct_commit", "untracked_merge"])

        # uncommitted guarded change in the main checkout is reported
        (self.tmp / "src/direct.ts").write_text("y\n", encoding="utf-8")
        types = [f["type"] for f in json.loads(self.cli("audit", "--json").stdout)["findings"]]
        self.assertIn("uncommitted_guarded_changes", types)
        git(self.tmp, "checkout", "--", "src/direct.ts")

        gov_path = self.tmp / ".harness/governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["exemptions"] = [
            {"commit": direct_sha[:7], "task": "T01", "reason": "test"},
            {"commit": merge_sha[:7], "task": "T01", "reason": "test"},
        ]
        gov_path.write_text(json.dumps(gov), encoding="utf-8")
        self.assertEqual(self.cli("audit").returncode, 0, msg=self.cli("audit").stdout)

        # audit_since excludes older history
        gov["exemptions"] = []
        gov["audit_since"] = merge_sha
        gov_path.write_text(json.dumps(gov), encoding="utf-8")
        self.assertEqual(self.cli("audit").returncode, 0)

    def test_audit_flags_missing_plan_section_and_done_without_receipt(self) -> None:
        self.add_basic_task()
        (self.tmp / "docs/plans/p1.md").write_text("# Phase 1\n\n## Task `T01` — Seed task\n", encoding="utf-8")
        state_path = state_dir_of(self.tmp) / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["T01"]["status"] = "done"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        res = self.cli("audit", "--json")
        self.assertEqual(res.returncode, 1)
        found = {(f["type"], f.get("task")) for f in json.loads(res.stdout)["findings"]}
        self.assertIn(("missing_plan_section", "T02"), found)
        self.assertIn(("done_without_receipt", "T01"), found)


class TestGuardCommit(GovernanceTestBase):
    def stage(self, rel: str) -> None:
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content\n", encoding="utf-8")
        git(self.tmp, "add", rel)

    def guard(self, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_ALLOW_DIRECT_COMMIT"}
        env.update(env_extra or {})
        return self.cli("guard-commit", "--cwd", str(self.tmp), env=env)

    def test_blocks_guarded_paths_on_protected_branch(self) -> None:
        self.stage("src/app.ts")
        res = self.guard()
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.ts", res.stderr)
        self.assertIn("add-task", res.stderr)

    def test_allows_orchestrator_paths(self) -> None:
        self.stage("docs/plans/p2.md")
        self.stage(".harness/tasks.json")
        self.assertEqual(self.guard().returncode, 0)

    def test_allows_non_protected_branch(self) -> None:
        git(self.tmp, "checkout", "-q", "-b", "task/t09")
        self.stage("src/app.ts")
        self.assertEqual(self.guard().returncode, 0)

    def test_allows_merge_in_progress(self) -> None:
        self.stage("src/app.ts")
        (self.tmp / ".git" / "MERGE_HEAD").write_text(git(self.tmp, "rev-parse", "HEAD").stdout, encoding="utf-8")
        self.assertEqual(self.guard().returncode, 0)

    def test_env_bypass_warns(self) -> None:
        self.stage("package.json")
        res = self.guard({"HARNESS_ALLOW_DIRECT_COMMIT": "1"})
        self.assertEqual(res.returncode, 0)
        self.assertIn("WARNING", res.stderr)

    def test_install_hooks_and_real_pre_commit_blocks(self) -> None:
        (self.tmp / ".githooks").mkdir(exist_ok=True)
        hook_script = PRE_COMMIT_TMPL.read_text(encoding="utf-8").replace("{{CLI_CMD}}", "agent-harness")
        (self.tmp / ".githooks" / "pre-commit").write_text(hook_script, encoding="utf-8")
        first = self.cli("install-hooks")
        self.assertEqual(first.returncode, 0, msg=first.stderr)
        self.assertTrue(json.loads(first.stdout)["changed"])
        second = self.cli("install-hooks")
        self.assertFalse(json.loads(second.stdout)["changed"])
        self.assertEqual(git(self.tmp, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")
        self.stage("src/app.ts")
        env = _cli_env()
        env.pop("HARNESS_ALLOW_DIRECT_COMMIT", None)
        blocked = git(self.tmp, "commit", "-q", "-m", "direct", env=env)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("BLOCKED", blocked.stderr)
        env["HARNESS_ALLOW_DIRECT_COMMIT"] = "1"
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "direct", env=env).returncode, 0)


class TestT58VerifyCwdLockReceiptBindingSingleCommitMergeAndFreshClone(GovernanceTestBase):
    """T58: verify CWD lock, mandatory head_sha/tree_sha receipt binding, single-commit merge & zero-DB fresh clone."""

    def test_verify_cwd_lock_rejects_outside_and_allows_worktree_invocation(self) -> None:
        tid = self.add_basic_task()["id"]
        git(self.tmp, "add", ".harness/tasks.json", "docs/plans/p1.md")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: register T02").returncode, 0)
        claim = self.cli("claim", tid, "--agent", "w1")
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt = self.tmp / json.loads(claim.stdout)["lease"]["worktree_path"]
        (wt / "src/widget").mkdir(parents=True)
        (wt / "src/widget/w.txt").write_text("w\n", encoding="utf-8")
        git(wt, "add", "src/widget/w.txt")
        self.assertEqual(git(wt, "commit", "-q", "-m", "feat: widget").returncode, 0)

        # Out-of-worktree --cwd override (pointing to main checkout or elsewhere) is rejected with exit 3
        bad_main = self.cli("verify", tid, "--agent", "w1", "--cwd", str(self.tmp))
        self.assertEqual(bad_main.returncode, 3)
        self.assertIn("CWD_LOCKED", bad_main.stderr)

        other_dir = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-other-cwd-"))
        try:
            bad_other = self.cli("verify", tid, "--agent", "w1", "--cwd", str(other_dir))
            self.assertEqual(bad_other.returncode, 3)
            self.assertIn("CWD_LOCKED", bad_other.stderr)
        finally:
            shutil.rmtree(other_dir, ignore_errors=True)

        # Invoking verify & complete directly from inside .worktrees/<ID> resolves worktree against main root
        ver_in_wt = subprocess.run(
            [*CLI_CMD, "--root", str(wt), "verify", tid, "--agent", "w1"],
            capture_output=True, text=True, cwd=str(wt), env=_cli_env(),
        )
        self.assertEqual(ver_in_wt.returncode, 0, msg=ver_in_wt.stderr)
        comp_in_wt = subprocess.run(
            [*CLI_CMD, "--root", str(wt), "complete", tid, "--agent", "w1", "--summary", "ok"],
            capture_output=True, text=True, cwd=str(wt), env=_cli_env(),
        )
        self.assertEqual(comp_in_wt.returncode, 0, msg=comp_in_wt.stderr)

    def test_complete_and_merge_require_head_sha_and_tree_sha_on_git_receipts(self) -> None:
        from agent_harness import cli  # noqa: PLC0415

        tid = self.add_basic_task()["id"]
        claim = self.cli("claim", tid, "--agent", "w1")
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt = self.tmp / json.loads(claim.stdout)["lease"]["worktree_path"]
        (wt / "src/widget").mkdir(parents=True)
        (wt / "src/widget/w.txt").write_text("w\n", encoding="utf-8")
        git(wt, "add", "src/widget/w.txt")
        self.assertEqual(git(wt, "commit", "-q", "-m", "feat: widget").returncode, 0)
        self.assertEqual(self.cli("verify", tid, "--agent", "w1").returncode, 0)

        rpath = state_dir_of(self.tmp) / "receipts" / f"{tid}-attempt-1.json"
        original = json.loads(rpath.read_text(encoding="utf-8"))
        self.assertTrue(original.get("head_sha") and original.get("tree_sha") and original.get("hmac"))

        # Strip head_sha/tree_sha even with valid digest + HMAC -> complete MUST reject with exit 3
        stripped = {k: v for k, v in original.items() if k not in ("head_sha", "tree_sha", "digest", "hmac")}
        stripped["digest"] = cli.receipt_digest(stripped)
        stripped["hmac"] = cli.receipt_hmac(self.tmp, stripped)
        rpath.write_text(json.dumps(stripped, indent=2), encoding="utf-8")
        comp_bad = self.cli("complete", tid, "--agent", "w1", "--summary", "no binding")
        self.assertEqual(comp_bad.returncode, 3)
        self.assertIn("head_sha/tree_sha", comp_bad.stderr)

        # Restore valid receipt and complete -> then strip tree_sha -> merge MUST reject with exit 3
        rpath.write_text(json.dumps(original, indent=2), encoding="utf-8")
        self.assertEqual(self.cli("complete", tid, "--agent", "w1", "--summary", "ok").returncode, 0)
        rpath.write_text(json.dumps(stripped, indent=2), encoding="utf-8")
        merge_bad = self.cli("merge", tid)
        self.assertEqual(merge_bad.returncode, 3)
        self.assertIn("head_sha/tree_sha", merge_bad.stderr)

    def test_single_commit_atomic_merge_and_fresh_clone_zero_db_reconstruction(self) -> None:
        # Migrate fixture to docs/tasks/ board (zero legacy tasks.json) with docs/tasks/** in orchestrator_paths
        gov_path = self.tmp / ".harness" / "governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["orchestrator_paths"].append("docs/tasks/**")
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")

        self.assertEqual(self.cli("migrate-tasks").returncode, 0)
        (self.tmp / ".harness" / "tasks.json").unlink()
        t02 = self.add_basic_task("--id", "T02", "--depends-on", "T01")
        self.assertEqual(t02["id"], "T02")
        t03 = self.cli(
            "add-task", "--id", "T03", "--title", "Blocked item", "--plan-doc", "docs/plans/p1.md",
            "--owned", "src/blocked/**", "--verify", "true", "--dod", "blocked",
        )
        self.assertEqual(t03.returncode, 0, msg=t03.stderr)
        # Mark T03 blocked on the Markdown board to verify blocked reconstruction on fresh clone
        t03_md = self.tmp / "docs" / "tasks" / "T03.md"
        t03_md.write_text(t03_md.read_text(encoding="utf-8").replace("status: pending", "status: blocked", 1), encoding="utf-8")
        git(self.tmp, "add", "-A")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: switch to docs/tasks board").returncode, 0)

        commits_before = int(git(self.tmp, "rev-list", "--first-parent", "--count", "main").stdout.strip())

        # Execute T01 end-to-end and merge with single-commit atomic cmd_merge
        c1 = self.cli("claim", "T01", "--agent", "w1")
        self.assertEqual(c1.returncode, 0, msg=c1.stderr)
        wt1 = self.tmp / json.loads(c1.stdout)["lease"]["worktree_path"]
        (wt1 / "src/seed").mkdir(parents=True)
        (wt1 / "src/seed/seed.txt").write_text("seeded\n", encoding="utf-8")
        git(wt1, "add", "src/seed/seed.txt")
        self.assertEqual(git(wt1, "commit", "-q", "-m", "feat: seed").returncode, 0)
        self.assertEqual(self.cli("verify", "T01", "--agent", "w1").returncode, 0)
        self.assertEqual(self.cli("complete", "T01", "--agent", "w1", "--summary", "seeded").returncode, 0)

        m1 = self.cli("merge", "T01")
        self.assertEqual(m1.returncode, 0, msg=m1.stderr)
        merge_sha = json.loads(m1.stdout)["merge_commit"]

        # Exactly 1 commit added on main, docs/tasks/T01.md folded in, main working tree 100% clean!
        commits_after = int(git(self.tmp, "rev-list", "--first-parent", "--count", "main").stdout.strip())
        self.assertEqual(commits_after, commits_before + 1)
        self.assertEqual(git(self.tmp, "status", "--porcelain").stdout.strip(), "")
        t01_text = (self.tmp / "docs" / "tasks" / "T01.md").read_text(encoding="utf-8")
        self.assertIn("status: merged", t01_text)
        self.assertIn("merge_commit: null", t01_text)
        merge_msg = git(self.tmp, "log", "-1", "--format=%B").stdout
        self.assertIn("Harness-Task: T01", merge_msg)
        self.assertIn("Harness-Verified-Tree:", merge_msg)
        self.assertIn("Harness-Receipt-HMAC:", merge_msg)
        self.assertEqual(self.cli("audit", "--json").returncode, 0)

        # Fresh git clone with ZERO .git/harness/ state or receipts
        clone_dir = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-fresh-clone-"))
        try:
            self.assertEqual(git(clone_dir.parent, "clone", "-q", str(self.tmp), str(clone_dir)).returncode, 0)
            self.assertFalse((clone_dir / ".git" / "harness").exists())

            st_res = subprocess.run([*CLI_CMD, "--root", str(clone_dir), "status", "--json"], capture_output=True, text=True, env=_cli_env())
            self.assertEqual(st_res.returncode, 0, msg=st_res.stderr)
            st = json.loads(st_res.stdout)
            self.assertEqual(st["tasks"]["T01"]["status"], "done")
            self.assertEqual(st["tasks"]["T01"]["merge_commit"], merge_sha)
            self.assertEqual(st["tasks"]["T02"]["status"], "pending")
            self.assertEqual(st["tasks"]["T03"]["status"], "blocked")

            nxt_res = subprocess.run([*CLI_CMD, "--root", str(clone_dir), "next", "--json"], capture_output=True, text=True, env=_cli_env())
            self.assertEqual(nxt_res.returncode, 0, msg=nxt_res.stderr)
            self.assertEqual([t["id"] for t in json.loads(nxt_res.stdout)["ready_wave"]], ["T02"])

            # Even after init creates local state.json without receipts/, audit is clean on fresh clone
            self.assertEqual(subprocess.run([*CLI_CMD, "--root", str(clone_dir), "init"], capture_output=True, text=True, env=_cli_env()).returncode, 0)
            aud_res = subprocess.run([*CLI_CMD, "--root", str(clone_dir), "audit", "--json"], capture_output=True, text=True, env=_cli_env())
            self.assertEqual(aud_res.returncode, 0, msg=aud_res.stdout + aud_res.stderr)
            self.assertTrue(json.loads(aud_res.stdout)["clean"])
        finally:
            shutil.rmtree(clone_dir, ignore_errors=True)


class TestV2EnforcementAndTrailers(GovernanceTestBase):
    """V2-03: enforcement modes (advisory/scoped/strict), external-ledger, git-notes, and local-only leases."""

    def _run_task_to_merge(self, *, extra_env: dict[str, str] | None = None) -> tuple[str, dict]:
        tid = self.add_basic_task()["id"]
        claim = self.cli("claim", tid, "--agent", "w1", env=extra_env)
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt_rel = json.loads(claim.stdout)["lease"]["worktree_path"]
        wt = pathlib.Path(wt_rel) if pathlib.Path(wt_rel).is_absolute() else (self.tmp / wt_rel)
        (wt / "src/widget").mkdir(parents=True, exist_ok=True)
        (wt / "src/widget/w.txt").write_text("w\n", encoding="utf-8")
        git(wt, "add", "src/widget/w.txt")
        self.assertEqual(git(wt, "commit", "-q", "-m", "feat: widget").returncode, 0)
        ver = self.cli("verify", tid, "--agent", "w1", env=extra_env)
        self.assertEqual(ver.returncode, 0, msg=ver.stderr + ver.stdout)
        comp = self.cli("complete", tid, "--agent", "w1", "--summary", "widget", env=extra_env)
        self.assertEqual(comp.returncode, 0, msg=comp.stderr)
        mg = self.cli("merge", tid, env=extra_env)
        self.assertEqual(mg.returncode, 0, msg=mg.stderr)
        return tid, json.loads(mg.stdout)

    def test_advisory_and_scoped_enforcement_in_guard_commit_and_audit(self) -> None:
        gov_path = self.tmp / ".harness" / "governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["enforcement"] = "advisory"
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")

        # Advisory mode: guard-commit warns, logs DIRECT_COMMIT_ADVISORY, and exits 0
        (self.tmp / "src").mkdir(exist_ok=True)
        (self.tmp / "src" / "advisory.py").write_text("x = 1\n", encoding="utf-8")
        git(self.tmp, "add", "src/advisory.py")
        guard_adv = self.cli("guard-commit", "--cwd", str(self.tmp))
        self.assertEqual(guard_adv.returncode, 0, msg=guard_adv.stderr)
        self.assertIn("ADVISORY", guard_adv.stderr)
        events_text = (state_dir_of(self.tmp) / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("DIRECT_COMMIT_ADVISORY", events_text)

        # Commit direct change -> advisory audit warns with severity=warning and exits 0
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "direct advisory commit").returncode, 0)
        aud_adv = self.cli("audit", "--json")
        self.assertEqual(aud_adv.returncode, 0, msg=aud_adv.stdout + aud_adv.stderr)
        adv_data = json.loads(aud_adv.stdout)
        self.assertFalse(adv_data["clean"])
        self.assertEqual(adv_data["enforcement"], "advisory")
        self.assertTrue(all(f.get("severity") == "warning" for f in adv_data["findings"]))

        # Scoped mode: only configured guarded_paths block
        gov["enforcement"] = "scoped"
        gov["guarded_paths"] = ["src/v2/**"]
        gov["audit_since"] = git(self.tmp, "rev-parse", "HEAD").stdout.strip()
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")

        (self.tmp / "src" / "legacy").mkdir(parents=True, exist_ok=True)
        (self.tmp / "src" / "legacy" / "old.py").write_text("old = True\n", encoding="utf-8")
        git(self.tmp, "add", "src/legacy/old.py")
        self.assertEqual(self.cli("guard-commit", "--cwd", str(self.tmp)).returncode, 0)
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "legacy change").returncode, 0)
        self.assertEqual(self.cli("audit", "--json").returncode, 0)

        (self.tmp / "src" / "v2").mkdir(parents=True, exist_ok=True)
        (self.tmp / "src" / "v2" / "new.py").write_text("new = True\n", encoding="utf-8")
        git(self.tmp, "add", "src/v2/new.py")
        blocked = self.cli("guard-commit", "--cwd", str(self.tmp))
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("BLOCKED", blocked.stderr)
        self.assertIn("enforcement=scoped", blocked.stderr)

    def test_external_ledger_merge_and_audit_clean_commit_message(self) -> None:
        cfg = {
            "schema_version": 2,
            "project_name": "gov-test",
            "storage": {
                "profile": "in-repo-tracked",
                "harness_home": ".harness",
                "docs_dir": "docs",
                "tasks_dir": "docs/tasks",
                "worktrees_dir": ".worktrees",
                "trailers": "external-ledger",
                "lease_sync": "local-only",
            },
            "governance": {
                "protected_branch": "main",
                "enforcement": "strict",
                "guarded_paths": ["src/**"],
            },
        }
        (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        gov_path = self.tmp / ".harness" / "governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["require_trailers"] = True
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")
        git(self.tmp, "add", ".harness/config.json", ".harness/governance.json")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: enable external-ledger").returncode, 0)

        tid, mg = self._run_task_to_merge()
        self.assertEqual(mg["trailer_mode"], "external-ledger")
        msg = git(self.tmp, "log", "-1", "--format=%B").stdout
        self.assertNotIn("Harness-Task:", msg)
        self.assertNotIn("Harness-Receipt-HMAC:", msg)

        ledger = state_dir_of(self.tmp) / "ledger.jsonl"
        self.assertTrue(ledger.is_file())
        entries = [json.loads(ln) for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(e["commit_sha"] == mg["merge_commit"] and e["task_id"] == tid for e in entries))

        aud = self.cli("audit", "--json")
        self.assertEqual(aud.returncode, 0, msg=aud.stdout + aud.stderr)
        self.assertTrue(json.loads(aud.stdout)["clean"])

    def test_git_notes_merge_and_audit_clean_commit_message(self) -> None:
        cfg = {
            "schema_version": 2,
            "project_name": "gov-test",
            "storage": {
                "profile": "in-repo-tracked",
                "harness_home": ".harness",
                "docs_dir": "docs",
                "tasks_dir": "docs/tasks",
                "worktrees_dir": ".worktrees",
                "trailers": "git-notes",
                "lease_sync": "local-only",
            },
            "governance": {
                "protected_branch": "main",
                "enforcement": "strict",
                "guarded_paths": ["src/**"],
            },
        }
        (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        gov_path = self.tmp / ".harness" / "governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["require_trailers"] = True
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")
        git(self.tmp, "add", ".harness/config.json", ".harness/governance.json")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: enable git-notes").returncode, 0)

        tid, mg = self._run_task_to_merge()
        self.assertEqual(mg["trailer_mode"], "git-notes")
        msg = git(self.tmp, "log", "-1", "--format=%B").stdout
        self.assertNotIn("Harness-Task:", msg)

        note = git(self.tmp, "notes", "--ref=refs/notes/agent-harness", "show", mg["merge_commit"])
        self.assertEqual(note.returncode, 0, msg=note.stderr)
        self.assertIn(f"Harness-Task: {tid}", note.stdout)

        aud = self.cli("audit", "--json")
        self.assertEqual(aud.returncode, 0, msg=aud.stdout + aud.stderr)
        self.assertTrue(json.loads(aud.stdout)["clean"])

    def test_local_only_lease_sync_never_pushes_task_refs_to_remote(self) -> None:
        bare = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-bare-"))
        try:
            self.assertEqual(git(bare, "init", "-q", "--bare").returncode, 0)
            self.assertEqual(git(self.tmp, "remote", "add", "origin", str(bare)).returncode, 0)
            self.assertEqual(git(self.tmp, "push", "-q", "origin", "main").returncode, 0)

            cfg = {
                "schema_version": 2,
                "project_name": "gov-test",
                "storage": {
                    "profile": "in-repo-tracked",
                    "harness_home": ".harness",
                    "docs_dir": "docs",
                    "tasks_dir": "docs/tasks",
                    "worktrees_dir": ".worktrees",
                    "trailers": "external-ledger",
                    "lease_sync": "local-only",
                },
            }
            (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            git(self.tmp, "add", ".harness/config.json")
            self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: local-only").returncode, 0)

            self._run_task_to_merge()
            remote_refs = git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/task/").stdout.strip()
            self.assertEqual(remote_refs, "")
        finally:
            shutil.rmtree(bare, ignore_errors=True)


class TestV210CiReceiptsDeliverAndSync(GovernanceTestBase):
    """V2-10: CI evidence HMAC receipts, Markdown v2 frontmatter, hybrid verify, deliver, stacked PR & sync."""

    def _write_plugin_module(self, mod_name: str, source: str) -> tuple[pathlib.Path, dict[str, str]]:
        plugin_dir = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-v210-plugin-"))
        self.addCleanup(lambda: shutil.rmtree(plugin_dir, ignore_errors=True))
        (plugin_dir / f"{mod_name}.py").write_text(source, encoding="utf-8")
        env = {"PYTHONPATH": f"{plugin_dir}{os.pathsep}{SRC_DIR}"}
        return plugin_dir, env

    def _prepare_completed_task(
        self,
        tid: str,
        *,
        owned: str,
        file_rel: str,
        depends_on: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        verify_extra: list[str] | None = None,
    ) -> pathlib.Path:
        add_args = [
            "add-task",
            "--id", tid,
            "--title", f"Task {tid}",
            "--plan-doc", "docs/plans/p1.md",
            "--owned", owned,
            "--verify", f"python3 -c \"import pathlib; assert pathlib.Path('{file_rel}').exists()\"",
            "--dod", f"{file_rel} exists",
        ]
        for dep in depends_on or []:
            add_args.extend(["--depends-on", dep])
        res_add = self.cli(*add_args, env=extra_env)
        self.assertEqual(res_add.returncode, 0, msg=res_add.stderr)

        claim = self.cli("claim", tid, "--agent", f"worker-{tid}", env=extra_env)
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt_rel = json.loads(claim.stdout)["lease"]["worktree_path"]
        wt = pathlib.Path(wt_rel) if pathlib.Path(wt_rel).is_absolute() else (self.tmp / wt_rel)
        target_file = wt / file_rel
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(f"content-{tid}\n", encoding="utf-8")
        git(wt, "add", file_rel)
        self.assertEqual(git(wt, "commit", "-q", "-m", f"feat: {tid}").returncode, 0)

        ver = self.cli("verify", tid, "--agent", f"worker-{tid}", *(verify_extra or []), env=extra_env)
        self.assertEqual(ver.returncode, 0, msg=ver.stderr + ver.stdout)
        comp = self.cli("complete", tid, "--agent", f"worker-{tid}", "--summary", f"done {tid}", env=extra_env)
        self.assertEqual(comp.returncode, 0, msg=comp.stderr + comp.stdout)
        return wt

    def test_security_receipt_ci_evidence_hmac_and_validation(self) -> None:
        from agent_harness.core import security as sec  # noqa: PLC0415

        key = sec.load_or_create_secret(self.tmp)
        head, tree = sec.head_and_tree(self.tmp)

        # Legacy receipt without ci_evidence remains 100% valid when require_ci=False
        legacy = sec.build_receipt(
            task_id="T01",
            agent_id="w1",
            attempt=1,
            worktree=self.tmp,
            commands=["true"],
            exit_codes=[0],
            key=key,
        )
        self.assertNotIn("ci_evidence", legacy.to_dict())
        self.assertEqual(
            sec.validate_receipt(legacy, key=key, task_id="T01", current_head=head, current_tree=tree),
            [],
        )
        # Missing ci_evidence rejected when require_ci=True
        missing_probs = sec.validate_receipt(
            legacy, key=key, task_id="T01", current_head=head, current_tree=tree, require_ci=True
        )
        self.assertTrue(any("CI_EVIDENCE_MISSING" in p for p in missing_probs), msg=missing_probs)

        # Valid receipt with ci_evidence bound to current_head
        valid_ci = {
            "mode": "hybrid",
            "provider": "github_actions",
            "head_sha": head,
            "sha_verified": True,
            "passed": True,
            "runs": [
                {
                    "provider": "github_actions",
                    "run_id": "101",
                    "workflow_name": "ci.yml",
                    "conclusion": "success",
                    "head_sha": head,
                    "passed": True,
                }
            ],
        }
        signed = sec.build_receipt(
            task_id="T01",
            agent_id="w1",
            attempt=1,
            worktree=self.tmp,
            commands=["true"],
            exit_codes=[0],
            key=key,
            ci_evidence=valid_ci,
        )
        self.assertTrue(signed.passed)
        self.assertIn("ci_evidence", signed.to_dict())
        self.assertEqual(
            sec.validate_receipt(signed, key=key, task_id="T01", current_head=head, current_tree=tree, require_ci=True),
            [],
        )

        # Tampering with ci_evidence breaks HMAC immediately
        tampered_dict = signed.to_dict()
        tampered_dict["ci_evidence"]["provider"] = "tampered_provider"
        tampered_probs = sec.validate_receipt(
            tampered_dict, key=key, task_id="T01", current_head=head, current_tree=tree
        )
        self.assertTrue(any("HMAC_INVALID" in p for p in tampered_probs), msg=tampered_probs)

        # Mismatched ci_evidence.head_sha (even if freshly signed) is rejected
        bad_sha_ci = dict(valid_ci, head_sha="0" * 40)
        bad_sha_receipt = sec.build_receipt(
            task_id="T01",
            agent_id="w1",
            attempt=1,
            worktree=self.tmp,
            commands=["true"],
            exit_codes=[0],
            key=key,
            ci_evidence=bad_sha_ci,
        )
        self.assertFalse(bad_sha_receipt.passed)
        bad_probs = sec.validate_receipt(
            bad_sha_receipt, key=key, task_id="T01", current_head=head, current_tree=tree
        )
        self.assertTrue(any("CI_HEAD_SHA_MISMATCH" in p for p in bad_probs), msg=bad_probs)

    def test_markdown_board_optional_v2_frontmatter_roundtrip_and_byte_compat(self) -> None:
        from agent_harness.core.ports import TaskSpec, TaskStatus  # noqa: PLC0415
        from agent_harness.providers.markdown_board import parse_task_markdown, serialize_task_markdown  # noqa: PLC0415

        plain = TaskSpec(id="T10", title="Plain task", owned_paths=("src/a.py",), verify_commands=("true",), dod=("ok",))
        plain_md = serialize_task_markdown(plain)
        for absent_key in ("workflow_id:", "pr_url:", "pr_number:", "delivery_status:", "repo:", "cross_repo_refs:"):
            self.assertNotIn(absent_key, plain_md)

        rich = TaskSpec(
            id="T11",
            title="PR task",
            status=TaskStatus.AWAITING_REVIEW,
            owned_paths=("src/b.py",),
            verify_commands=("true",),
            dod=("ok",),
            repo="api",
            cross_repo_refs=("core@main:schema.json",),
            workflow_id="dev-standard",
            pr_url="https://github.com/acme/repo/pull/42",
            pr_number=42,
            delivery_status="awaiting_review",
        )
        rich_md = serialize_task_markdown(rich)
        self.assertIn("workflow_id: dev-standard", rich_md)
        self.assertIn("pr_number: 42", rich_md)
        self.assertIn("delivery_status: awaiting_review", rich_md)
        self.assertIn('pr_url: "https://github.com/acme/repo/pull/42"', rich_md)
        self.assertIn("repo: api", rich_md)
        self.assertIn("cross_repo_refs:", rich_md)

        parsed = parse_task_markdown(rich_md)
        self.assertEqual(parsed.workflow_id, "dev-standard")
        self.assertEqual(parsed.pr_url, "https://github.com/acme/repo/pull/42")
        self.assertEqual(parsed.pr_number, 42)
        self.assertEqual(parsed.delivery_status, "awaiting_review")
        self.assertEqual(parsed.repo, "api")
        self.assertEqual(parsed.cross_repo_refs, ("core@main:schema.json",))
        self.assertEqual(parsed.metadata, {})

    def test_verify_hybrid_mode_with_plugin_ci_provider_and_tamper_rejection(self) -> None:
        _, env = self._write_plugin_module(
            "mock_ci_v210",
            "\n".join(
                [
                    "from agent_harness.core.ports import CiCheckResult",
                    "class MockCiProvider:",
                    "    def __init__(self, target='', params=None, root=None):",
                    "        self.params = params or {}",
                    "    def trigger_or_watch(self, *, branch, head_sha, workflows=(), timeout_sec=600, poll_interval_sec=10):",
                    "        mode = self.params.get('mode', 'pass')",
                    "        wf_list = list(workflows) or ['ci.yml']",
                    "        sha = ('0' * 40) if mode == 'bad_sha' else head_sha",
                    "        passed = mode == 'pass'",
                    "        conclusion = 'success' if passed else 'failure'",
                    "        return [",
                    "            CiCheckResult(",
                    "                provider='mock_ci',",
                    "                run_id='501',",
                    "                workflow_name=wf,",
                    "                conclusion=conclusion,",
                    "                head_sha=sha,",
                    "                run_url='https://ci.example/runs/501',",
                    "                passed=passed,",
                    "                details={'requested_workflow': wf},",
                    "            )",
                    "            for wf in wf_list",
                    "        ]",
                    "    def get_status(self, *, branch, head_sha, workflows=()):",
                    "        return self.trigger_or_watch(branch=branch, head_sha=head_sha, workflows=workflows)",
                ]
            )
            + "\n",
        )
        tid = self.add_basic_task()["id"]
        claim = self.cli("claim", tid, "--agent", "w1", env=env)
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        wt = self.tmp / json.loads(claim.stdout)["lease"]["worktree_path"]
        (wt / "src/widget").mkdir(parents=True, exist_ok=True)
        (wt / "src/widget/w.txt").write_text("ok\n", encoding="utf-8")
        git(wt, "add", "src/widget/w.txt")
        self.assertEqual(git(wt, "commit", "-q", "-m", "feat: widget").returncode, 0)

        # Mismatched CI head_sha fails hybrid verify (exit 1) and blocks complete (exit 3)
        bad_ver = self.cli(
            "verify", tid, "--agent", "w1",
            "--mode", "hybrid", "--ci-workflow", "ci.yml",
            "--ci-provider", "plugin://mock_ci_v210:MockCiProvider?mode=bad_sha",
            env=env,
        )
        self.assertEqual(bad_ver.returncode, 1, msg=bad_ver.stdout + bad_ver.stderr)
        bad_receipt = json.loads(bad_ver.stdout)
        self.assertFalse(bad_receipt["passed"])
        self.assertFalse(bad_receipt["ci_evidence"]["passed"])
        self.assertEqual(self.cli("complete", tid, "--agent", "w1", "--summary", "should fail", env=env).returncode, 3)

        # Passing hybrid verify embeds signed ci_evidence bound to HEAD
        ok_ver = self.cli(
            "verify", tid, "--agent", "w1",
            "--mode", "hybrid", "--ci-workflow", "ci.yml",
            "--ci-provider", "plugin://mock_ci_v210:MockCiProvider?mode=pass",
            env=env,
        )
        self.assertEqual(ok_ver.returncode, 0, msg=ok_ver.stdout + ok_ver.stderr)
        receipt = json.loads(ok_ver.stdout)
        self.assertEqual(receipt["verification_mode"], "hybrid")
        self.assertTrue(receipt["passed"])
        self.assertTrue(receipt["ci_evidence"]["passed"])
        self.assertEqual(receipt["ci_evidence"]["head_sha"], receipt["head_sha"])

        # Tampering ci_evidence on disk causes complete to reject (exit 3)
        rpath = state_dir_of(self.tmp) / "receipts" / f"{tid}-attempt-1.json"
        tampered = json.loads(rpath.read_text(encoding="utf-8"))
        tampered["ci_evidence"]["provider"] = "forged"
        rpath.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        self.assertEqual(self.cli("complete", tid, "--agent", "w1", "--summary", "tampered", env=env).returncode, 3)

        # Restoring valid signed receipt lets complete & deliver --strategy local-merge succeed
        rpath.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        self.assertEqual(self.cli("complete", tid, "--agent", "w1", "--summary", "hybrid ok", env=env).returncode, 0)
        deliv = self.cli("deliver", tid, "--strategy", "local-merge", env=env)
        self.assertEqual(deliv.returncode, 0, msg=deliv.stderr + deliv.stdout)
        deliv_data = json.loads(deliv.stdout)
        self.assertTrue(deliv_data["merged"])
        self.assertEqual(deliv_data["strategy"], "local-merge")
        self.assertEqual(self.cli("audit", "--json", env=env).returncode, 0)

    def test_deliver_requires_explicit_strategy_and_supports_branch_only(self) -> None:
        self._prepare_completed_task("T02", owned="src/b/**", file_rel="src/b/b.txt")

        # Without CLI --strategy or workflow/config delivery block -> refuses with STRATEGY_REQUIRED (exit 2)
        no_strat = self.cli("deliver", "T02")
        self.assertEqual(no_strat.returncode, 2)
        self.assertIn("STRATEGY_REQUIRED", no_strat.stderr)

        # branch-only marks delivered on state
        bo = self.cli("deliver", "T02", "--strategy", "branch-only")
        self.assertEqual(bo.returncode, 0, msg=bo.stderr + bo.stdout)
        bo_data = json.loads(bo.stdout)
        self.assertTrue(bo_data["delivered"])
        self.assertEqual(bo_data["status"], "delivered")
        state = json.loads((state_dir_of(self.tmp) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["tasks"]["T02"]["status"], "delivered")
        self.assertEqual(state["tasks"]["T02"]["delivery_status"], "delivered")

    def test_deliver_pull_request_stealth_stacked_pr_and_sync_unlocks_dependents(self) -> None:
        # Migrate to docs/tasks/ Markdown board so board persistence is verified end-to-end
        gov_path = self.tmp / ".harness" / "governance.json"
        gov = json.loads(gov_path.read_text(encoding="utf-8"))
        gov["orchestrator_paths"].append("docs/tasks/**")
        gov_path.write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(self.cli("migrate-tasks").returncode, 0)
        (self.tmp / ".harness" / "tasks.json").unlink()
        git(self.tmp, "add", "-A")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: markdown board").returncode, 0)

        record_file = self.tmp / ".git" / "mock_pr_log.json"
        merge_flag_file = self.tmp / ".git" / "mock_pr_merged.flag"
        _, env = self._write_plugin_module(
            "mock_delivery_v210",
            "\n".join(
                [
                    "import json, pathlib",
                    "from agent_harness.core.ports import DeliveryResult",
                    "class MockDeliveryProvider:",
                    "    def __init__(self, target='', params=None, root=None):",
                    "        self.params = params or {}",
                    "        self.record_path = pathlib.Path(self.params['record'])",
                    "        self.flag_path = pathlib.Path(self.params['flag'])",
                    "    def deliver(self, task, *, branch, base_branch='main', title='', body='', strategy='pull-request', merge_owner='human', stealth=False, dry_run=False, metadata=None):",
                    "        log = json.loads(self.record_path.read_text('utf-8')) if self.record_path.exists() else []",
                    "        pr_num = 100 + len(log) + 1",
                    "        log.append({'task_id': task.id, 'branch': branch, 'base_branch': base_branch, 'title': title, 'body': body, 'stealth': stealth, 'pr_number': pr_num})",
                    "        self.record_path.write_text(json.dumps(log, indent=2), encoding='utf-8')",
                    "        return DeliveryResult(strategy='pull-request', task_id=task.id, branch=branch, merged=False, pr_number=pr_num, pr_url=f'https://github.com/acme/repo/pull/{pr_num}', status='awaiting_review', details={'base_branch': base_branch, 'stealth': stealth})",
                    "    def sync_status(self, task, *, branch='', pr_number=None, pr_url=''):",
                    "        merged = self.flag_path.exists()",
                    "        return DeliveryResult(strategy='pull-request', task_id=task.id, branch=branch, merged=merged, merge_commit='abc1234567890' if merged else '', pr_number=pr_number, pr_url=pr_url, status='merged' if merged else 'awaiting_review')",
                ]
            )
            + "\n",
        )
        provider_uri = f"plugin://mock_delivery_v210:MockDeliveryProvider?record={record_file}&flag={merge_flag_file}"

        # Enable external-ledger stealth trailers + pull-request delivery in config.json
        cfg = {
            "schema_version": 2,
            "project_name": "gov-test",
            "storage": {
                "profile": "in-repo-tracked",
                "harness_home": ".harness",
                "docs_dir": "docs",
                "tasks_dir": "docs/tasks",
                "worktrees_dir": ".worktrees",
                "trailers": "external-ledger",
                "lease_sync": "local-only",
            },
            "delivery": {
                "strategy": "pull-request",
                "merge_owner": "human",
                "dependent_policy": "wait_for_merge",
            },
        }
        (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        git(self.tmp, "add", ".harness/config.json")
        self.assertEqual(git(self.tmp, "commit", "-q", "-m", "chore: pr config").returncode, 0)

        # Complete T02 and register dependent T03
        wt2 = self._prepare_completed_task("T02", owned="src/p1/**", file_rel="src/p1/a.txt", extra_env=env)
        self.assertTrue(wt2.exists())
        res_t03 = self.cli(
            "add-task", "--id", "T03", "--title", "Child task", "--plan-doc", "docs/plans/p1.md",
            "--owned", "src/p2/**", "--verify", "python3 -c \"import pathlib; assert pathlib.Path('src/p2/b.txt').exists()\"",
            "--dod", "child exists", "--depends-on", "T02", env=env,
        )
        self.assertEqual(res_t03.returncode, 0, msg=res_t03.stderr)

        # Deliver T02 via config.json pull-request strategy (no --strategy flag needed!)
        deliv2 = self.cli("deliver", "T02", "--delivery-provider", provider_uri, env=env)
        self.assertEqual(deliv2.returncode, 0, msg=deliv2.stderr + deliv2.stdout)
        d2 = json.loads(deliv2.stdout)
        self.assertEqual(d2["status"], "awaiting_review")
        self.assertEqual(d2["pr_number"], 101)
        self.assertEqual(d2["pr_url"], "https://github.com/acme/repo/pull/101")

        # Stealth PR scrubbing: zero Harness-* trailers or agent-harness branding in PR body/title
        pr_records = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(len(pr_records), 1)
        self.assertTrue(pr_records[0]["stealth"])
        self.assertNotIn("Harness-", pr_records[0]["body"])
        self.assertNotIn("agent-harness", pr_records[0]["body"].lower())

        # Board frontmatter persisted pr_url, pr_number, delivery_status, awaiting_review
        t02_md = (self.tmp / "docs" / "tasks" / "T02.md").read_text(encoding="utf-8")
        self.assertIn("status: awaiting_review", t02_md)
        self.assertIn("pr_number: 101", t02_md)
        self.assertIn("delivery_status: awaiting_review", t02_md)

        # Under wait_for_merge, T03 is still blocked while T02 is awaiting_review
        nxt_wait = json.loads(self.cli("next", "--json", env=env).stdout)
        self.assertNotIn("T03", [t["id"] for t in nxt_wait["ready_wave"]])

        # Switch config.json to stacked_pr -> T03 unlocks immediately while T02 is awaiting_review!
        cfg["delivery"]["dependent_policy"] = "stacked_pr"
        (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        nxt_stack = json.loads(self.cli("next", "--json", env=env).stdout)
        self.assertIn("T03", [t["id"] for t in nxt_stack["ready_wave"]])

        # Claim, implement, verify, complete, and deliver T03 as a stacked PR targeting task/t02!
        c3 = self.cli("claim", "T03", "--agent", "w3", env=env)
        self.assertEqual(c3.returncode, 0, msg=c3.stderr)
        wt3 = self.tmp / json.loads(c3.stdout)["lease"]["worktree_path"]
        (wt3 / "src/p2").mkdir(parents=True, exist_ok=True)
        (wt3 / "src/p2/b.txt").write_text("child\n", encoding="utf-8")
        git(wt3, "add", "src/p2/b.txt")
        self.assertEqual(git(wt3, "commit", "-q", "-m", "feat: child").returncode, 0)
        self.assertEqual(self.cli("verify", "T03", "--agent", "w3", env=env).returncode, 0)
        self.assertEqual(self.cli("complete", "T03", "--agent", "w3", "--summary", "child done", env=env).returncode, 0)
        deliv3 = self.cli("deliver", "T03", "--stacked", "--delivery-provider", provider_uri, env=env)
        self.assertEqual(deliv3.returncode, 0, msg=deliv3.stderr + deliv3.stdout)
        pr_records = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(pr_records[-1]["task_id"], "T03")
        self.assertEqual(pr_records[-1]["base_branch"], "task/t02")

        # Register T04 depending on T03 under wait_for_merge -> initially blocked
        cfg["delivery"]["dependent_policy"] = "wait_for_merge"
        (self.tmp / ".harness" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        res_t04 = self.cli(
            "add-task", "--id", "T04", "--title", "After sync", "--plan-doc", "docs/plans/p1.md",
            "--owned", "src/p3/**", "--verify", "true", "--dod", "ok", "--depends-on", "T03", env=env,
        )
        self.assertEqual(res_t04.returncode, 0, msg=res_t04.stderr)
        self.assertNotIn("T04", [t["id"] for t in json.loads(self.cli("next", "--json", env=env).stdout)["ready_wave"]])

        # Simulate remote PR merge -> `sync --json` transitions T02 & T03 to merged, unlocks T04, and cleans worktrees!
        merge_flag_file.write_text("merged\n", encoding="utf-8")
        sync_res = self.cli("sync", "--delivery-provider", provider_uri, "--json", env=env)
        self.assertEqual(sync_res.returncode, 0, msg=sync_res.stderr + sync_res.stdout)
        sync_data = json.loads(sync_res.stdout)
        self.assertIn("T02", sync_data["merged_tasks"])
        self.assertIn("T03", sync_data["merged_tasks"])
        self.assertIn("T04", sync_data["unlocked_dependents"])
        self.assertIn("T04", sync_data["ready_wave"])
        self.assertFalse(wt2.exists())
        self.assertFalse(wt3.exists())

        t03_md = (self.tmp / "docs" / "tasks" / "T03.md").read_text(encoding="utf-8")
        self.assertIn("status: merged", t03_md)
        self.assertIn("delivery_status: merged", t03_md)
        events_txt = (state_dir_of(self.tmp) / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("TASK_MERGED", events_txt)
        nxt_after = json.loads(self.cli("next", "--json", env=env).stdout)
        self.assertIn("T04", [t["id"] for t in nxt_after["ready_wave"]])


if __name__ == "__main__":
    unittest.main()
