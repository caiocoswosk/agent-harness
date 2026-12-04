"""Tests for repository inspection (`core/inspect_repo.py`) and live diagnostics (`core/doctor.py`)."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import types
import unittest
from unittest import mock

import agent_harness.core.doctor as doctor_mod

from agent_harness.bootstrap import bootstrap_project
from agent_harness.core.doctor import (
    DoctorCheck,
    DoctorReport,
    render_doctor_text,
    run_doctor,
)
from agent_harness.core.inspect_repo import (
    inspect_repository,
    render_inspection_text,
)


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res


def _init_git_repo(path: pathlib.Path, *, initial_commit: bool = True) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    if initial_commit:
        (path / "README.md").write_text("# Demo\n", encoding="utf-8")
        _git(path, "add", "README.md")
        _git(path, "commit", "-m", "initial commit")
    return path


def _make_fake_bin(tmp: pathlib.Path, tools: tuple[str, ...]) -> pathlib.Path:
    bin_dir = tmp / "fake_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        script = bin_dir / tool
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return bin_dir


class InspectRepositoryTests(unittest.TestCase):
    def test_non_git_directory_inspection_is_safe_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "plain"
            root.mkdir()
            (root / "notes.txt").write_text("hello\n", encoding="utf-8")

            before_files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            report = inspect_repository(root)
            after_files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

            self.assertEqual(before_files, after_files)
            self.assertFalse(report["is_git_repo"])
            self.assertIsNone(report["current_branch"])
            self.assertEqual(report["commit_count"], 0)
            self.assertEqual(report["repo_age_profile"], "greenfield")
            self.assertEqual(report["stacks"]["detected"], ["generic"])
            self.assertEqual(report["size"]["tracked_file_count"], 0)
            self.assertFalse(report["size"]["has_lfs"])
            self.assertTrue(any("git init" in n for n in report["recommendations"]["notes"]))

    def test_greenfield_repo_with_zero_commits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(pathlib.Path(td) / "fresh", initial_commit=False)
            (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

            report = inspect_repository(repo)
            self.assertTrue(report["is_git_repo"])
            self.assertEqual(report["current_branch"], "main")
            self.assertEqual(report["default_branch"], "main")
            self.assertEqual(report["commit_count"], 0)
            self.assertEqual(report["repo_age_profile"], "greenfield")
            self.assertEqual(report["stacks"]["detected"], ["python"])
            self.assertIn("pyproject.toml", report["stacks"]["manifests"])
            self.assertEqual(report["recommendations"]["storage_profile"], "in-repo-tracked")
            self.assertEqual(report["recommendations"]["enforcement"], "strict")

    def test_brownfield_multi_stack_ci_hooks_agent_docs_and_lfs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(pathlib.Path(td) / "legacy", initial_commit=True)

            # Create manifests and lockfiles across multiple ecosystems
            (repo / "pyproject.toml").write_text("[project]\nname = 'legacy'\n", encoding="utf-8")
            (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            (repo / "package.json").write_text('{"name": "legacy"}\n', encoding="utf-8")
            (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            (repo / "go.mod").write_text("module example.com/legacy\n", encoding="utf-8")
            (repo / "go.sum").write_text("", encoding="utf-8")
            (repo / "Cargo.toml").write_text("[package]\nname = 'legacy'\n", encoding="utf-8")
            (repo / "Cargo.lock").write_text("", encoding="utf-8")
            (repo / "pom.xml").write_text("<project/>\n", encoding="utf-8")
            (repo / "Gemfile").write_text("source 'https://rubygems.org'\n", encoding="utf-8")
            (repo / "Legacy.csproj").write_text("<Project/>\n", encoding="utf-8")

            # CI workflows
            gh_wf = repo / ".github" / "workflows" / "ci.yml"
            gh_wf.parent.mkdir(parents=True, exist_ok=True)
            gh_wf.write_text("name: CI\n", encoding="utf-8")
            (repo / ".gitlab-ci.yml").write_text("stages: [test]\n", encoding="utf-8")

            # Existing hook managers & hooks
            (repo / ".husky").mkdir()
            (repo / ".pre-commit-config.yaml").write_text("repos: []\n", encoding="utf-8")
            (repo / "lefthook.yml").write_text("pre-commit: {}\n", encoding="utf-8")
            (repo / ".overcommit.yml").write_text("PreCommit: {}\n", encoding="utf-8")
            git_hook = repo / ".git" / "hooks" / "pre-commit"
            git_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            git_hook.chmod(0o755)
            _git(repo, "config", "core.hooksPath", ".husky")

            # Agent docs (mix of tracked and untracked)
            (repo / "AGENTS.md").write_text("# Team Agent Rules\n", encoding="utf-8")
            (repo / "CLAUDE.local.md").write_text("# Local Notes\n", encoding="utf-8")
            claude_dir = repo / ".claude"
            claude_dir.mkdir()
            (claude_dir / "settings.json").write_text("{}\n", encoding="utf-8")

            # Docs dirs & Git LFS
            (repo / "docs").mkdir()
            (repo / "adr").mkdir()
            (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

            _git(repo, "add", "pyproject.toml", "package.json", "AGENTS.md", ".claude/settings.json", ".gitattributes")
            _git(repo, "commit", "-m", "add project files")

            # Add commits to cross brownfield threshold (>= 10)
            for idx in range(10):
                f = repo / f"file_{idx}.txt"
                f.write_text(f"v{idx}\n", encoding="utf-8")
                _git(repo, "add", f.name)
                _git(repo, "commit", "-m", f"commit {idx}")

            report = inspect_repository(repo)
            self.assertEqual(report["repo_age_profile"], "brownfield")
            self.assertGreaterEqual(report["commit_count"], 12)

            for stack in ("python", "node", "go", "rust", "java", "ruby", "dotnet"):
                self.assertIn(stack, report["stacks"]["detected"])
            self.assertIn("Legacy.csproj", report["stacks"]["manifests"])
            self.assertIn("uv.lock", report["stacks"]["lockfiles"])
            self.assertIn("pnpm-lock.yaml", report["stacks"]["lockfiles"])

            self.assertEqual(report["ci"]["providers"], ["github_actions", "gitlab_ci"])
            self.assertIn(".github/workflows/ci.yml", report["ci"]["workflows"])
            self.assertIn(".gitlab-ci.yml", report["ci"]["workflows"])

            hooks = report["existing_hooks"]
            self.assertEqual(hooks["core_hooks_path"], ".husky")
            self.assertTrue(hooks["husky"])
            self.assertTrue(hooks["pre_commit"])
            self.assertTrue(hooks["lefthook"])
            self.assertTrue(hooks["overcommit"])
            self.assertTrue(hooks["git_pre_commit_exists"])
            self.assertTrue(hooks["has_any"])
            self.assertTrue(hooks["has_external_hooks"])

            docs_by_path = {d["path"]: d for d in report["agent_docs"]}
            self.assertTrue(docs_by_path["AGENTS.md"]["tracked"])
            self.assertFalse(docs_by_path["CLAUDE.local.md"]["tracked"])
            self.assertTrue(docs_by_path[".claude"]["tracked"])
            self.assertEqual(docs_by_path[".claude"]["kind"], "dir")

            self.assertIn("README.md", report["docs_dirs"])
            self.assertIn("docs", report["docs_dirs"])
            self.assertIn("adr", report["docs_dirs"])

            self.assertTrue(report["size"]["has_lfs"])
            self.assertTrue(report["size"]["recommend_sparse_worktree"])
            self.assertGreaterEqual(report["size"]["tracked_file_count"], 15)

            rec = report["recommendations"]
            self.assertEqual(rec["storage_profile"], "in-repo-untracked")
            self.assertEqual(rec["enforcement"], "advisory")
            self.assertTrue(rec["respect_existing_hooks"])
            self.assertGreaterEqual(len(rec["notes"]), 3)

            rendered = render_inspection_text(report)
            self.assertIn("Agent Harness Repository Inspection", rendered)
            self.assertIn("brownfield", rendered)
            self.assertIn("github_actions", rendered)
            self.assertIn("AGENTS.md (tracked)", rendered)
            self.assertIn("LFS=yes", rendered)

    def test_gitattributes_comment_does_not_false_positive_lfs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(pathlib.Path(td) / "nolfs")
            (repo / ".gitattributes").write_text("# *.bin filter=lfs\n*.txt text=auto\n", encoding="utf-8")
            report = inspect_repository(repo)
            self.assertFalse(report["size"]["has_lfs"])
            self.assertFalse(report["size"]["recommend_sparse_worktree"])

    def test_existing_harness_files_detected_after_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_git_repo(pathlib.Path(td) / "bootstrapped")
            bootstrap_project(repo, runtimes="all", with_ci=False)
            report = inspect_repository(repo)
            self.assertTrue(report["existing_harness"]["governance_json"])
            self.assertTrue(report["existing_harness"]["docs_tasks"])
            self.assertTrue(report["existing_harness"]["is_initialized"])


class DoctorTests(unittest.TestCase):
    def _checks_by_id(self, report: DoctorReport) -> dict[str, DoctorCheck]:
        return {c.id: c for c in report.checks}

    def test_doctor_check_status_validation(self) -> None:
        with self.assertRaises(ValueError):
            DoctorCheck(id="bad", category="test", status="broken", message="invalid")

    def test_healthy_bootstrapped_repo_passes_all_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "healthy")
            bootstrap_project(repo, runtimes="all", with_ci=False)

            secret_file = repo / ".git" / "harness" / "secret"
            secret_file.parent.mkdir(parents=True, exist_ok=True)
            secret_file.write_text("a" * 64, encoding="utf-8")
            secret_file.chmod(0o600)

            fake_bin = _make_fake_bin(tmp, ("gh",))
            env = {
                "HOME": str(tmp / "home"),
                "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "HARNESS_RUNTIME": "antigravity",
                "HARNESS_SESSION": "gemini-pro:high",
            }
            report = run_doctor(
                repo,
                env=env,
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
            )

            self.assertTrue(report.ok, render_doctor_text(report))
            self.assertEqual(report.summary["fail"], 0)
            self.assertEqual(report.summary["ok"], 6)

            by_id = self._checks_by_id(report)
            self.assertEqual(by_id["runtime_detection"].status, "ok")
            self.assertEqual(by_id["storage_and_footprint"].status, "ok")
            self.assertEqual(by_id["hooks_and_adapters"].status, "ok")
            self.assertEqual(by_id["pre_commit_and_governance"].status, "ok")
            self.assertEqual(by_id["worktrees_and_state"].status, "ok")
            self.assertEqual(by_id["optional_integrations"].status, "ok")

            payload = report.to_dict()
            serialized = json.dumps(payload)
            roundtrip = json.loads(serialized)
            self.assertTrue(roundtrip["ok"])
            self.assertEqual(len(roundtrip["checks"]), 6)

            text = render_doctor_text(report)
            self.assertIn("Agent Harness Doctor: PASS", text)
            self.assertIn("✅", text)
            self.assertEqual(text, render_doctor_text(payload))

    def test_runtime_transcript_introspection_and_missing_transcript_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "rt")
            bootstrap_project(repo, runtimes="all", with_ci=False)

            transcript = tmp / "transcript.jsonl"
            transcript.write_text(
                json.dumps({"metadata": {"model": "claude-sonnet-4", "reasoning_effort": "high"}}) + "\n",
                encoding="utf-8",
            )

            report_ok = run_doctor(
                repo,
                env={
                    "HOME": str(tmp / "home"),
                    "ANTIGRAVITY_CONVERSATION_ID": "conv-123",
                    "HARNESS_TRANSCRIPT_PATH": str(transcript),
                },
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
                check_cli_tools=False,
            )
            rt_check = self._checks_by_id(report_ok)["runtime_detection"]
            self.assertEqual(rt_check.status, "ok")
            self.assertEqual(rt_check.details["runtime"], "antigravity")
            self.assertEqual(rt_check.details["model"], "claude-sonnet-4")
            self.assertEqual(rt_check.details["effort"], "high")
            self.assertEqual(rt_check.details["source"], "transcript")

            # Missing explicit transcript path must fail
            report_fail = run_doctor(
                repo,
                env={
                    "HOME": str(tmp / "home"),
                    "HARNESS_TRANSCRIPT_PATH": str(tmp / "does-not-exist.jsonl"),
                },
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
                check_cli_tools=False,
            )
            self.assertFalse(report_fail.ok)
            rt_fail = self._checks_by_id(report_fail)["runtime_detection"]
            self.assertEqual(rt_fail.status, "fail")
            self.assertIsNotNone(rt_fail.fix_command)
            self.assertIn("HARNESS_TRANSCRIPT_PATH", rt_fail.fix_command or "")

    def test_stealth_in_repo_untracked_leak_detection_and_clean_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "stealth_untracked")
            home_dir = tmp / "home"
            global_hooks = home_dir / ".gemini" / "antigravity" / "hooks.json"
            global_hooks.parent.mkdir(parents=True, exist_ok=True)
            global_hooks.write_text(
                json.dumps({"agent-harness-status": {"SessionStart": [{"command": "agent-harness hook session-start"}]}}),
                encoding="utf-8",
            )

            harness_dir = repo / ".harness"
            harness_dir.mkdir()
            (harness_dir / "config.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "project_name": "stealth_untracked",
                        "storage": {
                            "profile": "in-repo-untracked",
                            "harness_home": ".harness",
                            "docs_dir": ".harness/docs",
                            "tasks_dir": ".harness/tasks",
                            "worktrees_dir": ".worktrees",
                            "trailers": "external-ledger",
                            "lease_sync": "local-only",
                        },
                        "governance": {"protected_branch": "main", "enforcement": "advisory"},
                    }
                ),
                encoding="utf-8",
            )
            (harness_dir / "governance.json").write_text(
                json.dumps({"protected_branch": "main", "enforcement": "advisory", "guarded_paths": ["src/**"]}),
                encoding="utf-8",
            )
            git_hook = repo / ".git" / "hooks" / "pre-commit"
            git_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            git_hook.chmod(0o755)

            env = {"HOME": str(home_dir), "HARNESS_SESSION": "standard:medium"}

            # 1. Without .git/info/exclude -> .harness/ leaks in git status -> MUST FAIL
            leak_report = run_doctor(
                repo,
                env=env,
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
                check_cli_tools=False,
            )
            self.assertFalse(leak_report.ok)
            st_leak = self._checks_by_id(leak_report)["storage_and_footprint"]
            self.assertEqual(st_leak.status, "fail")
            self.assertIn(".harness/config.json", st_leak.details["leaked_paths"])
            self.assertIn("info/exclude", st_leak.fix_command or "")

            # 2. Add .harness/ and .worktrees/ to .git/info/exclude -> clean git status -> MUST PASS
            exclude_file = repo / ".git" / "info" / "exclude"
            exclude_file.write_text(
                exclude_file.read_text(encoding="utf-8") + "\n.harness/\n.worktrees/\nCLAUDE.local.md\n",
                encoding="utf-8",
            )
            clean_report = run_doctor(
                repo,
                env=env,
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
                check_cli_tools=False,
            )
            self.assertTrue(clean_report.ok, render_doctor_text(clean_report))
            self.assertEqual(self._checks_by_id(clean_report)["storage_and_footprint"].status, "ok")
            self.assertEqual(self._checks_by_id(clean_report)["hooks_and_adapters"].status, "ok")

            # 3. Force-staged .harness file -> MUST FAIL with git rm --cached fix
            _git(repo, "add", "-f", ".harness/config.json")
            staged_report = run_doctor(
                repo,
                env=env,
                xdg_config_home=tmp / "xdg_cfg",
                xdg_data_home=tmp / "xdg_data",
                check_cli_tools=False,
            )
            self.assertFalse(staged_report.ok)
            st_staged = self._checks_by_id(staged_report)["storage_and_footprint"]
            self.assertEqual(st_staged.status, "fail")
            self.assertIn("git rm --cached", st_staged.fix_command or "")

    def test_stealth_external_home_via_xdg_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "stealth_ext")
            xdg_cfg = tmp / "xdg_cfg"
            xdg_data = tmp / "xdg_data"
            home_dir = tmp / "home"

            ext_home = xdg_data / "agent-harness" / "projects" / "stealth_ext"
            ext_home.mkdir(parents=True, exist_ok=True)
            (ext_home / "config.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "project_name": "stealth_ext",
                        "storage": {
                            "profile": "external-home",
                            "harness_home": str(ext_home),
                            "docs_dir": str(ext_home / "docs"),
                            "tasks_dir": str(ext_home / "tasks"),
                            "worktrees_dir": str(ext_home / "worktrees"),
                            "trailers": "external-ledger",
                            "lease_sync": "local-only",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (ext_home / "governance.json").write_text(
                json.dumps({"protected_branch": "main", "enforcement": "scoped", "guarded_paths": ["src/**"]}),
                encoding="utf-8",
            )

            reg_path = xdg_cfg / "agent-harness" / "projects.json"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "projects": {
                            "stealth_ext": {
                                "repo_root": str(repo.resolve()),
                                "profile": "external-home",
                                "harness_home": str(ext_home),
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            global_claude = home_dir / ".claude" / "settings.json"
            global_claude.parent.mkdir(parents=True, exist_ok=True)
            global_claude.write_text(
                json.dumps({"hooks": {"SessionStart": [{"command": "agent-harness hook claude-session-start"}]}}),
                encoding="utf-8",
            )
            git_hook = repo / ".git" / "hooks" / "pre-commit"
            git_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            git_hook.chmod(0o755)

            env = {"HOME": str(home_dir), "CLAUDE_CODE": "1", "HARNESS_SESSION": "sonnet:medium"}

            clean_report = run_doctor(
                repo,
                env=env,
                xdg_config_home=xdg_cfg,
                xdg_data_home=xdg_data,
                check_cli_tools=False,
            )
            self.assertTrue(clean_report.ok, render_doctor_text(clean_report))
            st = self._checks_by_id(clean_report)["storage_and_footprint"]
            self.assertEqual(st.status, "ok")
            self.assertEqual(st.details["profile"], "external-home")

            # Introduce a leaked .harness file inside the repo -> MUST FAIL
            (repo / ".harness").mkdir()
            (repo / ".harness" / "leak.json").write_text("{}", encoding="utf-8")
            leak_report = run_doctor(
                repo,
                env=env,
                xdg_config_home=xdg_cfg,
                xdg_data_home=xdg_data,
                check_cli_tools=False,
            )
            self.assertFalse(leak_report.ok)
            st_fail = self._checks_by_id(leak_report)["storage_and_footprint"]
            self.assertEqual(st_fail.status, "fail")
            self.assertIn(".harness/leak.json", st_fail.details["leaked_paths"])
            self.assertIsNotNone(st_fail.fix_command)

    def test_invalid_hook_json_and_skill_frontmatter_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "bad_adapters")
            bootstrap_project(repo, runtimes="all", with_ci=False)
            env = {"HOME": str(tmp / "home"), "HARNESS_SESSION": "pro:high"}

            # 1. Corrupt .agents/hooks.json
            hooks_json = repo / ".agents" / "hooks.json"
            original_hooks = hooks_json.read_text(encoding="utf-8")
            hooks_json.write_text("{broken json", encoding="utf-8")
            rep1 = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep1.ok)
            self.assertEqual(self._checks_by_id(rep1)["hooks_and_adapters"].status, "fail")

            # 2. Restore hooks.json, corrupt .claude/settings.json
            hooks_json.write_text(original_hooks, encoding="utf-8")
            claude_settings = repo / ".claude" / "settings.json"
            original_claude = claude_settings.read_text(encoding="utf-8")
            claude_settings.write_text('["not-an-object"]', encoding="utf-8")
            rep2 = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep2.ok)
            self.assertEqual(self._checks_by_id(rep2)["hooks_and_adapters"].status, "fail")

            # 3. Restore settings.json, break SKILL.md frontmatter
            claude_settings.write_text(original_claude, encoding="utf-8")
            skill_md = repo / ".agents" / "skills" / "harness-worker" / "SKILL.md"
            skill_md.write_text("---\nname: harness-worker\n---\nMissing description\n", encoding="utf-8")
            rep3 = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep3.ok)
            chk3 = self._checks_by_id(rep3)["hooks_and_adapters"]
            self.assertEqual(chk3.status, "fail")
            self.assertIn("description", chk3.message)

    def test_pre_commit_executable_bit_shell_syntax_governance_and_husky_coexistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "hooks_check")
            bootstrap_project(repo, runtimes="all", with_ci=False)
            env = {"HOME": str(tmp / "home"), "HARNESS_SESSION": "pro:high"}

            hook = repo / ".githooks" / "pre-commit"
            original_hook = hook.read_text(encoding="utf-8")

            # 1. Remove executable bit -> fail with chmod +x fix
            hook.chmod(0o644)
            rep_noexec = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep_noexec.ok)
            chk_noexec = self._checks_by_id(rep_noexec)["pre_commit_and_governance"]
            self.assertEqual(chk_noexec.status, "fail")
            self.assertIn("chmod +x", chk_noexec.fix_command or "")

            # 2. Invalid shell syntax -> fail via sh -n
            hook.write_text("#!/bin/sh\nif [ 1 -eq 1 ; then\n  echo oops\n", encoding="utf-8")
            hook.chmod(0o755)
            rep_syntax = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep_syntax.ok)
            chk_syntax = self._checks_by_id(rep_syntax)["pre_commit_and_governance"]
            self.assertEqual(chk_syntax.status, "fail")
            self.assertIn("sh -n", chk_syntax.message)

            # 3. Restore valid hook, add Husky while core.hooksPath=.githooks -> warn
            hook.write_text(original_hook, encoding="utf-8")
            hook.chmod(0o755)
            (repo / ".husky").mkdir()
            rep_husky = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertTrue(rep_husky.ok)
            chk_husky = self._checks_by_id(rep_husky)["pre_commit_and_governance"]
            self.assertEqual(chk_husky.status, "warn")
            self.assertIn("Husky", chk_husky.message)

            # 4. Invalid governance.enforcement -> fail
            gov_path = repo / ".harness" / "governance.json"
            gov = json.loads(gov_path.read_text(encoding="utf-8"))
            gov["enforcement"] = "invalid-mode"
            gov_path.write_text(json.dumps(gov), encoding="utf-8")
            rep_gov = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep_gov.ok)
            chk_gov = self._checks_by_id(rep_gov)["pre_commit_and_governance"]
            self.assertEqual(chk_gov.status, "fail")
            self.assertIn("enforcement", chk_gov.message)

    def test_secret_permissions_failure_and_prunable_worktree_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "state_check")
            bootstrap_project(repo, runtimes="all", with_ci=False)
            env = {"HOME": str(tmp / "home"), "HARNESS_SESSION": "pro:high"}

            secret_file = repo / ".git" / "harness" / "secret"
            secret_file.parent.mkdir(parents=True, exist_ok=True)
            secret_file.write_text("b" * 64, encoding="utf-8")
            secret_file.chmod(0o644)

            rep_bad_mode = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertFalse(rep_bad_mode.ok)
            chk_sec = self._checks_by_id(rep_bad_mode)["worktrees_and_state"]
            self.assertEqual(chk_sec.status, "fail")
            self.assertIn("chmod 600", chk_sec.fix_command or "")
            self.assertEqual(stat.S_IMODE(secret_file.stat().st_mode), 0o644)  # doctor did not mutate

            # Fix secret permissions, then create a stale/prunable worktree
            secret_file.chmod(0o600)
            wt_dir = tmp / "stale_wt"
            _git(repo, "worktree", "add", "-b", "task/stale", str(wt_dir), "HEAD")
            shutil.rmtree(wt_dir)

            rep_stale = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=False)
            self.assertTrue(rep_stale.ok)
            chk_wt = self._checks_by_id(rep_stale)["worktrees_and_state"]
            self.assertEqual(chk_wt.status, "warn")
            self.assertEqual(chk_wt.fix_command, "git worktree prune")

    def test_optional_cli_tools_missing_warns_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "no_gh")
            bootstrap_project(repo, runtimes="all", with_ci=False)

            # Empty PATH ensures neither gh nor glab is found
            env = {
                "HOME": str(tmp / "home"),
                "PATH": "",
                "HARNESS_SESSION": "standard:medium",
            }
            report = run_doctor(repo, env=env, xdg_config_home=tmp / "cfg", xdg_data_home=tmp / "data", check_cli_tools=True)
            self.assertTrue(report.ok)
            chk_opt = self._checks_by_id(report)["optional_integrations"]
            self.assertEqual(chk_opt.status, "warn")
            self.assertIsNone(chk_opt.details["gh"])
            self.assertIsNone(chk_opt.details["glab"])

            rendered = render_doctor_text(report)
            self.assertIn("⚠️", rendered)
            self.assertIn("Fix:", rendered)

    def test_render_doctor_text_includes_fail_marker_and_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            non_git = pathlib.Path(td) / "not_a_repo"
            non_git.mkdir()
            report = run_doctor(
                non_git,
                env={"HOME": td, "PATH": ""},
                xdg_config_home=pathlib.Path(td) / "cfg",
                xdg_data_home=pathlib.Path(td) / "data",
                check_cli_tools=True,
            )
            self.assertFalse(report.ok)
            text = render_doctor_text(report)
            self.assertIn("Agent Harness Doctor: FAIL", text)
            self.assertIn("❌", text)
            self.assertIn("Fix: git init", text)

    def test_doctor_leverages_layout_project_resolver_when_available(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_git_repo(tmp / "layout_backed")
            ext_home = tmp / "ext_home"
            ext_home.mkdir()
            (ext_home / "governance.json").write_text(
                json.dumps({"protected_branch": "main", "enforcement": "strict", "guarded_paths": ["src/**"]}),
                encoding="utf-8",
            )
            git_hook = repo / ".git" / "hooks" / "pre-commit"
            git_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            git_hook.chmod(0o755)
            home_dir = tmp / "home"
            global_hooks = home_dir / ".gemini" / "antigravity" / "hooks.json"
            global_hooks.parent.mkdir(parents=True, exist_ok=True)
            global_hooks.write_text(
                json.dumps({"agent-harness-status": {"SessionStart": [{"command": "agent-harness hook session-start"}]}}),
                encoding="utf-8",
            )

            fake_layout = types.SimpleNamespace(
                profile="external-home",
                harness_home=ext_home,
                config_path=ext_home / "config.json",
                docs_dir=ext_home / "docs",
                tasks_dir=ext_home / "tasks",
                worktrees_dir=ext_home / "worktrees",
                governance_path=ext_home / "governance.json",
                config={"storage": {"profile": "external-home"}},
            )

            class FakeResolver:
                def __init__(self, *, xdg_config_home=None, xdg_data_home=None) -> None:
                    self.xdg_config_home = xdg_config_home
                    self.xdg_data_home = xdg_data_home

                def resolve(self, path: pathlib.Path) -> object:
                    return fake_layout

            fake_mod = types.SimpleNamespace(ProjectResolver=FakeResolver)
            with mock.patch.object(doctor_mod, "_layout_mod", fake_mod):
                report = run_doctor(
                    repo,
                    env={"HOME": str(home_dir), "HARNESS_SESSION": "pro:high"},
                    xdg_config_home=tmp / "cfg",
                    xdg_data_home=tmp / "data",
                    check_cli_tools=False,
                )

            self.assertTrue(report.ok, render_doctor_text(report))
            st = self._checks_by_id(report)["storage_and_footprint"]
            self.assertEqual(st.status, "ok")
            self.assertEqual(st.details["source"], "layout_resolver")
            self.assertEqual(st.details["profile"], "external-home")


if __name__ == "__main__":
    unittest.main()
