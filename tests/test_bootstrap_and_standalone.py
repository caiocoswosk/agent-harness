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


class TestV2ProfilesInspectDoctorStorageAndGlobalHooks(unittest.TestCase):
    """V2-03: inspect, doctor, storage status/migrate, stealth bootstrap, global hooks, and safe hook chaining."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-v2-")).resolve()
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
        }
        if extra:
            base.update(extra)
        return base

    def _init_repo(self, name: str, *, with_agents_md: bool = True, with_ci: bool = False) -> pathlib.Path:
        repo = self.tmp / name
        repo.mkdir()
        self.assertEqual(_git(repo, "init", "-q", "-b", "main").returncode, 0)
        (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (repo / ".gitignore").write_text("*.pyc\n__pycache__/\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        if with_agents_md:
            (repo / "AGENTS.md").write_text("# Team AGENTS\nDo not overwrite me.\n", encoding="utf-8")
        if with_ci:
            wf = repo / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "ci.yml").write_text("name: CI\non: [push]\n", encoding="utf-8")
        self.assertEqual(_git(repo, "add", "-A").returncode, 0)
        self.assertEqual(_git(repo, "commit", "-q", "-m", "initial commit").returncode, 0)
        return repo

    def test_inspect_and_doctor_cli_subcommands(self) -> None:
        repo = self._init_repo("inspect-repo", with_agents_md=True, with_ci=True)

        insp_json = _cli(repo, "inspect", "--json", extra_env=self._iso_env())
        self.assertEqual(insp_json.returncode, 0, msg=insp_json.stderr)
        report = json.loads(insp_json.stdout)
        self.assertTrue(report["is_git_repo"])
        self.assertIn("python", report["stacks"]["detected"])
        self.assertIn("github_actions", report["ci"]["providers"])
        self.assertEqual(report["recommendations"]["storage_profile"], "in-repo-untracked")

        insp_txt = _cli(repo, "inspect", extra_env=self._iso_env())
        self.assertEqual(insp_txt.returncode, 0)
        self.assertIn("Agent Harness Repository Inspection", insp_txt.stdout)

        boot = _cli(repo, "bootstrap", "--profile", "in-repo-tracked", extra_env=self._iso_env())
        self.assertEqual(boot.returncode, 0, msg=boot.stderr)

        doc_json = _cli(repo, "doctor", "--json", extra_env=self._iso_env({"HARNESS_SESSION": "sonnet:medium"}))
        self.assertEqual(doc_json.returncode, 0, msg=doc_json.stdout + doc_json.stderr)
        doc_data = json.loads(doc_json.stdout)
        self.assertTrue(doc_data["ok"])
        self.assertEqual(doc_data["summary"]["fail"], 0)

        doc_txt = _cli(repo, "doctor", extra_env=self._iso_env({"HARNESS_SESSION": "sonnet:medium"}))
        self.assertEqual(doc_txt.returncode, 0)
        self.assertIn("Agent Harness Doctor: PASS", doc_txt.stdout)

    def test_stealth_in_repo_untracked_preserves_agents_md_and_clean_git_status(self) -> None:
        repo = self._init_repo("stealth-untracked", with_agents_md=True)
        orig_agents = (repo / "AGENTS.md").read_text(encoding="utf-8")
        orig_gitignore = (repo / ".gitignore").read_text(encoding="utf-8")

        boot = _cli(
            repo, "bootstrap", "--profile", "in-repo-untracked", "--enforcement", "advisory",
            extra_env=self._iso_env(),
        )
        self.assertEqual(boot.returncode, 0, msg=boot.stderr)
        boot_data = json.loads(boot.stdout)
        self.assertEqual(boot_data["profile"], "in-repo-untracked")
        self.assertTrue(boot_data["git_info_exclude_updated"])
        self.assertTrue(boot_data["xdg_registered"])
        self.assertTrue(boot_data["hooks_configured"])

        # Absolute stealth guarantees: clean git status, AGENTS.md & .gitignore untouched, core.hooksPath unset
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
        self.assertEqual((repo / ".gitignore").read_text(encoding="utf-8"), orig_gitignore)
        self.assertEqual(_git(repo, "config", "--get", "core.hooksPath").stdout.strip(), "")
        self.assertTrue((repo / ".git" / "hooks" / "pre-commit").is_file())
        self.assertIn(".harness/", (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

        st = _cli(repo, "storage", "status", "--json", extra_env=self._iso_env())
        self.assertEqual(st.returncode, 0, msg=st.stderr)
        st_data = json.loads(st.stdout)
        self.assertTrue(st_data["configured"])
        self.assertEqual(st_data["profile"], "in-repo-untracked")
        self.assertTrue(st_data["is_stealth"])
        self.assertTrue(st_data["git_status_clean"])
        self.assertTrue(st_data["registered_in_xdg"])

        doc = _cli(repo, "doctor", "--json", extra_env=self._iso_env({"HARNESS_SESSION": "sonnet:medium"}))
        self.assertEqual(doc.returncode, 0, msg=doc.stdout + doc.stderr)
        checks = {c["id"]: c for c in json.loads(doc.stdout)["checks"]}
        self.assertEqual(checks["storage_and_footprint"]["status"], "ok")

    def test_stealth_external_home_full_lifecycle_zero_repo_footprint(self) -> None:
        repo = self._init_repo("stealth-external", with_agents_md=True)
        ext_home = self.tmp / "ext-harness-home"
        orig_agents = (repo / "AGENTS.md").read_text(encoding="utf-8")

        boot = _cli(
            repo, "bootstrap", "--profile", "external-home", "--target-dir", str(ext_home),
            extra_env=self._iso_env(),
        )
        self.assertEqual(boot.returncode, 0, msg=boot.stderr)
        self.assertFalse((repo / ".harness").exists())
        self.assertFalse((repo / ".worktrees").exists())
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
        self.assertTrue((ext_home / "config.json").is_file())

        # Full task workflow in external-home stealth mode
        add = _cli(
            repo, "add-task",
            "--title", "Stealth bump",
            "--plan-doc", "docs/plans/stealth.md",
            "--owned", "src/app.py",
            "--verify", f"{sys.executable} -c \"import pathlib; assert 'VALUE = 2' in pathlib.Path('src/app.py').read_text()\"",
            "--dod", "VALUE bumped to 2",
            extra_env=self._iso_env(),
        )
        self.assertEqual(add.returncode, 0, msg=add.stderr)
        tid = json.loads(add.stdout)["task"]["id"]
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

        cl = _cli(repo, "claim", tid, "--agent", "w1", extra_env=self._iso_env())
        self.assertEqual(cl.returncode, 0, msg=cl.stderr)
        wt = pathlib.Path(json.loads(cl.stdout)["lease"]["worktree_path"])
        self.assertTrue(str(wt).startswith(str(ext_home)))
        self.assertFalse((repo / ".worktrees").exists())

        (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(_git(wt, "add", "src/app.py").returncode, 0)
        self.assertEqual(_git(wt, "commit", "-q", "-m", "feat: stealth bump").returncode, 0)
        self.assertEqual(_cli(wt, "verify", tid, "--agent", "w1", extra_env=self._iso_env()).returncode, 0)
        self.assertEqual(_cli(wt, "complete", tid, "--agent", "w1", "--summary", "done", extra_env=self._iso_env()).returncode, 0)

        mg = _cli(repo, "merge", tid, extra_env=self._iso_env())
        self.assertEqual(mg.returncode, 0, msg=mg.stderr)
        self.assertEqual(json.loads(mg.stdout)["trailer_mode"], "external-ledger")
        self.assertNotIn("Harness-Task:", _git(repo, "log", "-1", "--format=%B").stdout)
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

        aud = _cli(repo, "audit", "--json", extra_env=self._iso_env())
        self.assertEqual(aud.returncode, 0, msg=aud.stdout + aud.stderr)
        self.assertTrue(json.loads(aud.stdout)["clean"])

    def test_storage_migrate_cli_dry_run_and_roundtrip(self) -> None:
        repo = self._init_repo("migrate-repo", with_agents_md=False)
        boot = _cli(repo, "bootstrap", "--profile", "in-repo-tracked", "--no-ci", extra_env=self._iso_env())
        self.assertEqual(boot.returncode, 0, msg=boot.stderr)

        add = _cli(
            repo, "add-task", "--title", "Keep me", "--plan-doc", "docs/plans/p1.md",
            "--owned", "src/app.py", "--verify", "true", "--dod", "ok",
            extra_env=self._iso_env(),
        )
        self.assertEqual(add.returncode, 0, msg=add.stderr)

        ext_dir = self.tmp / "migrated-ext"
        dry = _cli(
            repo, "storage", "migrate", "--to", "external-home", "--target", str(ext_dir), "--dry-run",
            extra_env=self._iso_env(),
        )
        self.assertEqual(dry.returncode, 0, msg=dry.stderr)
        self.assertTrue(json.loads(dry.stdout)["dry_run"])
        self.assertFalse(ext_dir.exists())

        real = _cli(
            repo, "storage", "migrate", "--to", "external-home", "--target", str(ext_dir),
            extra_env=self._iso_env(),
        )
        self.assertEqual(real.returncode, 0, msg=real.stderr)
        real_data = json.loads(real.stdout)
        self.assertFalse(real_data["dry_run"])
        self.assertTrue(real_data["verified_integrity"])

        st = json.loads(_cli(repo, "storage", "status", "--json", extra_env=self._iso_env()).stdout)
        self.assertEqual(st["profile"], "external-home")
        task_st = json.loads(_cli(repo, "status", "--json", extra_env=self._iso_env()).stdout)
        self.assertIn("T01", task_st["tasks"])

        # Migrate back to in-repo-untracked
        to_untracked = _cli(repo, "storage", "migrate", "--to", "in-repo-untracked", extra_env=self._iso_env())
        self.assertEqual(to_untracked.returncode, 0, msg=to_untracked.stderr)
        st2 = json.loads(_cli(repo, "storage", "status", "--json", extra_env=self._iso_env()).stdout)
        self.assertEqual(st2["profile"], "in-repo-untracked")

    def test_install_runtime_hooks_global_merges_idempotently_and_discovers_stealth_repo(self) -> None:
        claude_dir = self.tmp / "custom_claude"
        agy_dir = self.tmp / "custom_agy"
        claude_dir.mkdir()
        agy_dir.mkdir()

        # Pre-existing user configs that must be preserved untouched
        (claude_dir / "settings.json").write_text(
            json.dumps({"model": "user-custom", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}, indent=2),
            encoding="utf-8",
        )
        (agy_dir / "hooks.json").write_text(
            json.dumps({"my-user-hook": {"enabled": True, "SessionStart": []}}, indent=2),
            encoding="utf-8",
        )

        # Dry-run writes nothing
        dry = _cli(
            self.tmp, "install-runtime-hooks", "--global", "--runtimes", "all",
            "--claude-dir", str(claude_dir), "--antigravity-dir", str(agy_dir), "--dry-run",
            extra_env=self._iso_env(),
        )
        self.assertEqual(dry.returncode, 0, msg=dry.stderr)
        self.assertTrue(json.loads(dry.stdout)["dry_run"])
        self.assertNotIn("SessionStart", json.loads((claude_dir / "settings.json").read_text())["hooks"])

        # Real install merges cleanly
        inst1 = _cli(
            self.tmp, "install-runtime-hooks", "--global", "--runtimes", "all",
            "--claude-dir", str(claude_dir), "--antigravity-dir", str(agy_dir),
            extra_env=self._iso_env(),
        )
        self.assertEqual(inst1.returncode, 0, msg=inst1.stderr)
        claude_cfg = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_cfg["model"], "user-custom")
        self.assertIn("PreToolUse", claude_cfg["hooks"])
        self.assertEqual(len(claude_cfg["hooks"]["SessionStart"]), 1)
        self.assertEqual(len(claude_cfg["hooks"]["SubagentStop"]), 1)

        agy_cfg = json.loads((agy_dir / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("my-user-hook", agy_cfg)
        self.assertIn("agent-harness-status", agy_cfg)

        # Second run is 100% idempotent
        inst2 = _cli(
            self.tmp, "install-runtime-hooks", "--global", "--runtimes", "all",
            "--claude-dir", str(claude_dir), "--antigravity-dir", str(agy_dir),
            extra_env=self._iso_env(),
        )
        self.assertEqual(inst2.returncode, 0, msg=inst2.stderr)
        self.assertTrue(all(not t["changed"] for t in json.loads(inst2.stdout)["targets"]))

        # Global hook discovery on stealth external-home repo vs unregistered repo
        stealth_repo = self._init_repo("hook-stealth", with_agents_md=True)
        self.assertEqual(
            _cli(stealth_repo, "bootstrap", "--profile", "external-home", extra_env=self._iso_env()).returncode, 0
        )
        h_agy = _cli(
            stealth_repo, "hook", "session-start",
            stdin_text=json.dumps({"cwd": str(stealth_repo)}),
            extra_env=self._iso_env(),
        )
        self.assertEqual(h_agy.returncode, 0, msg=h_agy.stderr)
        injected = json.loads(h_agy.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Stealth profile 'external-home'", injected)
        self.assertIn("AGENTS.md", injected)

        h_claude = _cli(
            stealth_repo, "hook", "claude-session-start",
            stdin_text=json.dumps({"cwd": str(stealth_repo)}),
            extra_env=self._iso_env(),
        )
        self.assertEqual(h_claude.returncode, 0, msg=h_claude.stderr)
        self.assertIn("Stealth profile 'external-home'", h_claude.stdout)

        # Unregistered git repo returns {} / silent exit 0
        unreg = self._init_repo("unregistered-repo", with_agents_md=False)
        h_unreg_agy = _cli(
            unreg, "hook", "session-start",
            stdin_text=json.dumps({"cwd": str(unreg)}),
            extra_env=self._iso_env(),
        )
        self.assertEqual(h_unreg_agy.returncode, 0)
        self.assertEqual(json.loads(h_unreg_agy.stdout), {})

        h_unreg_claude = _cli(
            unreg, "hook", "claude-session-start",
            stdin_text=json.dumps({"cwd": str(unreg)}),
            extra_env=self._iso_env(),
        )
        self.assertEqual(h_unreg_claude.returncode, 0)
        self.assertEqual(h_unreg_claude.stdout.strip(), "")

    def test_safe_hook_chaining_preserves_existing_git_hook_and_husky(self) -> None:
        # Case 1: Pre-existing custom .git/hooks/pre-commit is chained, not clobbered
        repo1 = self._init_repo("chain-git-hook", with_agents_md=False)
        marker = self.tmp / "existing-hook-ran.txt"
        existing_hook = repo1 / ".git" / "hooks" / "pre-commit"
        existing_hook.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n", encoding="utf-8")
        existing_hook.chmod(0o755)

        b1 = _cli(repo1, "bootstrap", "--profile", "in-repo-tracked", "--respect-existing-hooks", extra_env=self._iso_env())
        self.assertEqual(b1.returncode, 0, msg=b1.stderr)
        b1_data = json.loads(b1.stdout)
        self.assertEqual(b1_data["hook_strategy"], "git_hooks_chained")
        self.assertEqual(_git(repo1, "config", "--get", "core.hooksPath").stdout.strip(), "")
        self.assertTrue((repo1 / ".git" / "hooks" / "pre-commit.pre-harness").is_file())

        # Unguarded commit executes existing hook AND passes guard-commit
        (repo1 / "README.md").write_text("hi\n", encoding="utf-8")
        self.assertEqual(_git(repo1, "add", "README.md").returncode, 0)
        ok_commit = _git(repo1, "commit", "-q", "-m", "docs: readme", extra_env=self._iso_env())
        self.assertEqual(ok_commit.returncode, 0, msg=ok_commit.stderr)
        self.assertTrue(marker.is_file())

        # Guarded commit is blocked by chained agent-harness guard-commit
        (repo1 / "src" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
        self.assertEqual(_git(repo1, "add", "src/app.py").returncode, 0)
        blocked = _git(repo1, "commit", "-q", "-m", "illegal", extra_env=self._iso_env())
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("BLOCKED", blocked.stderr)

        # Case 2: Husky repo preserves core.hooksPath and chains .husky/pre-commit
        repo2 = self._init_repo("chain-husky", with_agents_md=False)
        husky_dir = repo2 / ".husky"
        husky_dir.mkdir()
        husky_hook = husky_dir / "pre-commit"
        husky_hook.write_text("#!/bin/sh\necho husky-ok\n", encoding="utf-8")
        husky_hook.chmod(0o755)
        self.assertEqual(_git(repo2, "config", "core.hooksPath", ".husky").returncode, 0)

        b2 = _cli(repo2, "bootstrap", "--profile", "in-repo-tracked", "--respect-existing-hooks", extra_env=self._iso_env())
        self.assertEqual(b2.returncode, 0, msg=b2.stderr)
        self.assertEqual(json.loads(b2.stdout)["hook_strategy"], "husky_chained")
        self.assertEqual(_git(repo2, "config", "--get", "core.hooksPath").stdout.strip(), ".husky")
        husky_text = husky_hook.read_text(encoding="utf-8")
        self.assertIn("echo husky-ok", husky_text)
        self.assertIn("guard-commit", husky_text)

        # Explicit --overwrite-hooks switches core.hooksPath to .githooks
        b3 = _cli(repo2, "bootstrap", "--profile", "in-repo-tracked", "--overwrite-hooks", extra_env=self._iso_env())
        self.assertEqual(b3.returncode, 0, msg=b3.stderr)
        self.assertEqual(_git(repo2, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")


if __name__ == "__main__":
    unittest.main()
