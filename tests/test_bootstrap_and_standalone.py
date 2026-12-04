#!/usr/bin/env python3
"""Tests for standalone packaging: bootstrap, presets, built-in hooks, protocol, and external repo E2E."""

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

from agent_harness import __version__  # noqa: E402
from agent_harness.bootstrap import bootstrap_project, detect_stack_presets  # noqa: E402

CLI_CMD = [sys.executable, "-m", "agent_harness"]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_STATE_DIR"}
    env.update(GIT_ENV)
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    if extra:
        env.update(extra)
    return env


def _git(cwd: pathlib.Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_env(extra_env),
    )


def _cli(cwd: pathlib.Path, *args: str, extra_env: dict[str, str] | None = None, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*CLI_CMD, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        input=stdin_text,
        env=_env(extra_env),
    )


class TestBootstrapAndStandalone(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-standalone-")).resolve()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_version_and_protocol_commands(self) -> None:
        ver = _cli(self.tmp, "--version")
        self.assertEqual(ver.returncode, 0, msg=ver.stderr)
        self.assertIn(__version__, ver.stdout)

        proto_path = _cli(self.tmp, "protocol", "--path")
        self.assertEqual(proto_path.returncode, 0, msg=proto_path.stderr)
        p = pathlib.Path(proto_path.stdout.strip())
        self.assertTrue(p.is_file())
        self.assertIn("agent-harness", p.read_text(encoding="utf-8"))

        proto_body = _cli(self.tmp, "protocol")
        self.assertEqual(proto_body.returncode, 0)
        self.assertIn("Work Intake", proto_body.stdout)

    def test_detect_stack_presets_and_multistack(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(detect_stack_presets(empty), ["generic"])

        poly = self.tmp / "poly"
        poly.mkdir()
        (poly / "package.json").write_text("{}", encoding="utf-8")
        (poly / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        self.assertEqual(detect_stack_presets(poly), ["node", "python"])

        go_dir = self.tmp / "goapp"
        go_dir.mkdir()
        (go_dir / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
        self.assertEqual(detect_stack_presets(go_dir), ["go"])

    def test_bootstrap_idempotent_and_reusable_workflow(self) -> None:
        repo = self.tmp / "py-repo"
        repo.mkdir()
        self.assertEqual(_git(repo, "init", "-q", "-b", "main").returncode, 0)
        (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        self.assertEqual(_git(repo, "add", "pyproject.toml").returncode, 0)
        self.assertEqual(_git(repo, "commit", "-q", "-m", "init").returncode, 0)

        res1 = _cli(repo, "bootstrap", "--preset", "auto", "--github-repo", "acme/agent-harness", "--harness-ref", "v1.0.0")
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        out1 = json.loads(res1.stdout)
        self.assertEqual(out1["presets"], ["python"])
        self.assertTrue(out1["hooks_configured"])
        self.assertIn(".harness/governance.json", out1["created"])
        self.assertIn(".claude/settings.json", out1["created"])
        self.assertIn(".agents/hooks.json", out1["created"])
        self.assertIn(".github/workflows/harness-governance.yml", out1["created"])

        gov = json.loads((repo / ".harness" / "governance.json").read_text(encoding="utf-8"))
        self.assertTrue(gov["audit_since"])
        self.assertIn("pyproject.toml", gov["guarded_paths"])
        self.assertTrue(gov["require_trailers"])

        wf = (repo / ".github" / "workflows" / "harness-governance.yml").read_text(encoding="utf-8")
        self.assertIn("uses: acme/agent-harness/.github/workflows/governance.yml@v1.0.0", wf)

        # Second run without --force skips every existing file cleanly
        res2 = _cli(repo, "bootstrap", "--preset", "auto")
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        out2 = json.loads(res2.stdout)
        self.assertEqual(out2["created"], [])
        self.assertIn("AGENTS.md", out2["skipped"])

    def test_full_external_repo_e2e_with_venv_symlink_hooks_and_fresh_clone(self) -> None:
        repo = self.tmp / "external-app"
        repo.mkdir()
        self.assertEqual(_git(repo, "init", "-q", "-b", "main").returncode, 0)
        (repo / "pyproject.toml").write_text("[project]\nname='external-app'\n", encoding="utf-8")
        (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "bin" / "marker").write_text("ok\n", encoding="utf-8")
        self.assertEqual(_git(repo, "add", "pyproject.toml", ".gitignore", "src/app.py").returncode, 0)
        self.assertEqual(_git(repo, "commit", "-q", "-m", "initial commit").returncode, 0)

        # Bootstrap with --commit WITHOUT passing --root (tests cwd git-toplevel discovery + baseline tag!)
        boot = _cli(repo, "bootstrap", "--preset", "auto", "--runtimes", "all", "--commit")
        self.assertEqual(boot.returncode, 0, msg=boot.stderr)
        boot_data = json.loads(boot.stdout)
        self.assertEqual(boot_data["baseline_tag"], "harness-baseline")
        self.assertTrue(boot_data["baseline_commit"])
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

        # Direct guarded commit is blocked by pre-commit hook!
        (repo / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
        self.assertEqual(_git(repo, "add", "src/app.py").returncode, 0)
        blocked = _git(repo, "commit", "-q", "-m", "direct illegal edit")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("BLOCKED", blocked.stderr)
        self.assertEqual(_git(repo, "reset", "HEAD", "src/app.py").returncode, 0)
        self.assertEqual(_git(repo, "checkout", "--", "src/app.py").returncode, 0)

        # Register task via default cwd discovery (no --root!)
        (repo / "docs" / "plans" / "feature.md").write_text("# Plan\n", encoding="utf-8")
        add = _cli(
            repo, "add-task",
            "--title", "Bump app value",
            "--plan-doc", "docs/plans/feature.md",
            "--owned", "src/app.py",
            "--verify", f"{sys.executable} -c \"import pathlib; assert 'VALUE = 2' in pathlib.Path('src/app.py').read_text()\"",
            "--dod", "VALUE is bumped to 2",
        )
        self.assertEqual(add.returncode, 0, msg=add.stderr)
        add_data = json.loads(add.stdout)
        tid = add_data.get("id") or add_data["task"]["id"]
        self.assertEqual(_git(repo, "add", "docs/tasks", "docs/plans").returncode, 0)
        self.assertEqual(_git(repo, "commit", "-q", "-m", f"chore(plan): register {tid}").returncode, 0)

        # Claim -> creates worktree & symlinks .venv since pyproject.toml is unowned
        cl = _cli(repo, "claim", tid, "--agent", "worker-1", "--runtime", "claude_code")
        self.assertEqual(cl.returncode, 0, msg=cl.stderr)
        wt = repo / json.loads(cl.stdout)["lease"]["worktree_path"]
        self.assertTrue((wt / ".venv").is_symlink())
        self.assertEqual((wt / ".venv" / "bin" / "marker").read_text(encoding="utf-8"), "ok\n")

        # Edit inside worktree, commit, verify, complete
        (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(_git(wt, "add", "src/app.py").returncode, 0)
        self.assertEqual(_git(wt, "commit", "-q", "-m", "feat: bump value").returncode, 0)
        self.assertEqual(_cli(wt, "verify", tid, "--agent", "worker-1").returncode, 0)
        self.assertEqual(_cli(wt, "complete", tid, "--agent", "worker-1", "--summary", "bumped").returncode, 0)

        # Merge atomically & audit cleanly
        mg = _cli(repo, "merge", tid)
        self.assertEqual(mg.returncode, 0, msg=mg.stderr)
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")
        aud = _cli(repo, "audit", "--json")
        self.assertEqual(aud.returncode, 0, msg=aud.stdout + aud.stderr)
        self.assertTrue(json.loads(aud.stdout)["clean"])

        # Built-in hooks work from cwd with zero hardcoded paths
        h_agy = _cli(repo, "hook", "session-start", stdin_text=json.dumps({"cwd": str(repo)}))
        self.assertEqual(h_agy.returncode, 0, msg=h_agy.stderr)
        injected = json.loads(h_agy.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[Agent Harness]", injected)
        h_claude = _cli(repo, "hook", "claude-session-start")
        self.assertEqual(h_claude.returncode, 0, msg=h_claude.stderr)
        self.assertIn("[Agent Harness]", h_claude.stdout)

        # Fresh git clone reconstructs 100% state & passes audit
        clone = self.tmp / "fresh-clone"
        self.assertEqual(_git(self.tmp, "clone", "-q", str(repo), str(clone)).returncode, 0)
        st = json.loads(_cli(clone, "status", "--json").stdout)
        self.assertEqual(st["tasks"][tid]["status"], "done")
        self.assertEqual(_cli(clone, "audit").returncode, 0)


if __name__ == "__main__":
    unittest.main()
