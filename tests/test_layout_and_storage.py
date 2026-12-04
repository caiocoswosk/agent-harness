#!/usr/bin/env python3
"""
Unit and integration tests for V2-01:
  1. ProjectLayout, canonical config.json v2 builders, and all 5 storage profiles
  2. ProjectResolver (XDG projects.json, worktree/subdir canonicalization, moved-repo fingerprint fallback, v1 fallback)
  3. `.git/info/exclude` managed block and 0-file `git status` stealth guarantees
  4. `security.py` external-ledger, git-notes, and advisory/scoped/strict enforcement
  5. `git_branch_lease.py` `lease_sync="local-only"` against a real bare remote + optional `trailer_mode`
  6. `migrate_storage` (`dry_run=True` and real round-trip migrations across profiles)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core import layout as lay  # noqa: E402
from agent_harness.core import security as sec  # noqa: E402
from agent_harness.core.glob_match import atomic_write_json  # noqa: E402
from agent_harness.core.ports import (  # noqa: E402
    HarnessError,
    ProviderConfigError,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.providers.git_branch_lease import (  # noqa: E402
    GitBranchLeaseCoordinator,
    parse_trailers,
    task_branch,
)
from agent_harness.providers.registry import PluginRegistry  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: pathlib.Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def write(root: pathlib.Path, rel: str, content: str = "x\n") -> pathlib.Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def init_repo(path: pathlib.Path, *, initial_files: dict[str, str] | None = None) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    files = initial_files if initial_files is not None else {"README.md": "# demo\n", "src/app.py": "print('ok')\n"}
    for rel, body in files.items():
        write(path, rel, body)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial commit")
    return path.resolve()


class _Clock:
    def __init__(self) -> None:
        self.now = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)

    def __call__(self) -> dt.datetime:
        return self.now


class CountingGit:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        return sec.run_git(cwd, *args)


# ---------------------------------------------------------------------------
# 1. Storage Profiles & ProjectLayout
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class StorageProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.xdg_cfg = self.tmp / "xdg_config"
        self.xdg_data = self.tmp / "xdg_data"
        self.repo = init_repo(self.tmp / "my-app")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_five_profiles_default_configs_and_layouts(self) -> None:
        ext_docs = self.tmp / "obsidian-docs"
        ext_home = self.tmp / "custom-home"

        # 1. in-repo-tracked
        cfg1 = lay.default_config_for_profile(self.repo, "in-repo-tracked", xdg_data_home=self.xdg_data)
        self.assertEqual(cfg1["schema_version"], lay.CONFIG_SCHEMA_VERSION)
        self.assertEqual(cfg1["storage"]["harness_home"], ".harness")
        self.assertEqual(cfg1["storage"]["docs_dir"], "docs")
        self.assertEqual(cfg1["storage"]["tasks_dir"], "docs/tasks")
        self.assertEqual(cfg1["storage"]["worktrees_dir"], ".worktrees")
        self.assertEqual(cfg1["storage"]["trailers"], "commit")
        self.assertEqual(cfg1["storage"]["lease_sync"], "remote")
        l1 = lay.layout_from_config(self.repo, cfg1, xdg_data_home=self.xdg_data)
        self.assertFalse(l1.is_stealth)
        self.assertEqual(l1.tasks_dir, self.repo / "docs" / "tasks")
        self.assertEqual(l1.state_dir, self.repo / ".git" / "harness")
        self.assertEqual(l1.external_ledger_path, self.repo / ".git" / "harness" / "ledger.jsonl")

        # 2. in-repo-hidden
        cfg2 = lay.default_config_for_profile(self.repo, "in-repo-hidden", xdg_data_home=self.xdg_data)
        l2 = lay.layout_from_config(self.repo, cfg2, xdg_data_home=self.xdg_data)
        self.assertFalse(l2.is_stealth)
        self.assertEqual(l2.docs_dir, self.repo / ".harness" / "docs")
        self.assertEqual(l2.tasks_dir, self.repo / ".harness" / "tasks")
        self.assertEqual(l2.trailers, "commit")
        self.assertEqual(l2.lease_sync, "remote")

        # 3. in-repo-untracked
        cfg3 = lay.default_config_for_profile(self.repo, "in-repo-untracked", xdg_data_home=self.xdg_data)
        l3 = lay.layout_from_config(self.repo, cfg3, xdg_data_home=self.xdg_data)
        self.assertTrue(l3.is_stealth)
        self.assertEqual(l3.harness_home, self.repo / ".harness")
        self.assertEqual(l3.docs_dir, self.repo / ".harness" / "docs")
        self.assertEqual(l3.tasks_dir, self.repo / ".harness" / "tasks")
        self.assertEqual(l3.worktrees_dir, self.repo / ".worktrees")
        self.assertEqual(l3.state_dir, self.repo / ".harness" / "state")
        self.assertEqual(l3.external_ledger_path, self.repo / ".harness" / "state" / "ledger.jsonl")
        self.assertEqual(l3.trailers, "external-ledger")
        self.assertEqual(l3.lease_sync, "local-only")

        # 4. external-docs
        cfg4 = lay.default_config_for_profile(
            self.repo, "external-docs", docs_dir=ext_docs, xdg_data_home=self.xdg_data
        )
        l4 = lay.layout_from_config(self.repo, cfg4, xdg_data_home=self.xdg_data)
        self.assertFalse(l4.is_stealth)
        self.assertEqual(l4.harness_home, self.repo / ".harness")
        self.assertEqual(l4.docs_dir, ext_docs)
        self.assertEqual(l4.tasks_dir, ext_docs / "tasks")
        self.assertEqual(l4.trailers, "commit")
        self.assertEqual(l4.lease_sync, "remote")

        # 5. external-home (both default XDG path and custom target_dir)
        cfg5_default = lay.default_config_for_profile(self.repo, "external-home", xdg_data_home=self.xdg_data)
        l5_default = lay.layout_from_config(self.repo, cfg5_default, xdg_data_home=self.xdg_data)
        self.assertTrue(l5_default.is_stealth)
        self.assertEqual(l5_default.harness_home, self.xdg_data / "agent-harness" / "projects" / "my-app")
        self.assertEqual(l5_default.worktrees_dir, l5_default.harness_home / "worktrees")
        self.assertEqual(l5_default.state_dir, l5_default.harness_home / "state")
        self.assertEqual(l5_default.trailers, "external-ledger")
        self.assertEqual(l5_default.lease_sync, "local-only")

        cfg5_custom = lay.default_config_for_profile(
            self.repo, "external-home", target_dir=ext_home, xdg_data_home=self.xdg_data
        )
        l5_custom = lay.layout_from_config(self.repo, cfg5_custom, xdg_data_home=self.xdg_data)
        self.assertEqual(l5_custom.harness_home, ext_home)
        self.assertEqual(l5_custom.docs_dir, ext_home / "docs")
        self.assertEqual(l5_custom.tasks_dir, ext_home / "tasks")
        self.assertEqual(l5_custom.worktrees_dir, ext_home / "worktrees")

    def test_template_vars_and_to_dict(self) -> None:
        cfg = lay.default_config_for_profile(
            self.repo, "in-repo-untracked", enforcement="scoped", guarded_paths=["src/**"], xdg_data_home=self.xdg_data
        )
        layout = lay.layout_from_config(self.repo, cfg, xdg_data_home=self.xdg_data)
        tvars = layout.template_vars()
        self.assertEqual(set(tvars.keys()), {
            "{{repo_root}}", "{{harness_home}}", "{{docs_dir}}",
            "{{tasks_dir}}", "{{worktrees_dir}}", "{{state_dir}}",
        })
        self.assertEqual(layout.render_template("Tasks live in {{tasks_dir}}"), f"Tasks live in {layout.tasks_dir}")
        as_dict = layout.to_dict()
        self.assertEqual(as_dict["profile"], "in-repo-untracked")
        self.assertEqual(as_dict["enforcement"], "scoped")
        self.assertTrue(as_dict["is_stealth"])
        # Must be cleanly JSON-serializable.
        json.dumps(as_dict)

    def test_validation_rejects_invalid_modes(self) -> None:
        with self.assertRaises(ValueError):
            lay.default_config_for_profile(self.repo, "unknown-profile")
        with self.assertRaises(ValueError):
            lay.default_config_for_profile(self.repo, "in-repo-tracked", enforcement="bogus")


# ---------------------------------------------------------------------------
# 2. ProjectResolver (XDG, Subdirs/Worktrees, Moved-Repo Fingerprint Fallback)
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class ProjectResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.xdg_cfg = self.tmp / "xdg_config"
        self.xdg_data = self.tmp / "xdg_data"
        self.resolver = lay.ProjectResolver(xdg_config_home=self.xdg_cfg, xdg_data_home=self.xdg_data)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unconfigured_repo_returns_none(self) -> None:
        repo = init_repo(self.tmp / "plain")
        self.assertIsNone(self.resolver.resolve(repo))

    def test_xdg_registration_subdir_and_worktree_resolution(self) -> None:
        repo = init_repo(self.tmp / "stealth-app")
        cfg = lay.default_config_for_profile(repo, "external-home", xdg_data_home=self.xdg_data)
        ext_home = pathlib.Path(cfg["storage"]["harness_home"])
        atomic_write_json(ext_home / "config.json", cfg)
        entry = self.resolver.register_project(repo, harness_home=ext_home, profile="external-home")
        self.assertEqual(entry["repo_root"], str(repo))
        self.assertEqual(len(self.resolver.list_projects()), 1)

        # Resolve from repo root, subdirectory, AND an external worktree!
        wt = ext_home / "worktrees" / "T01"
        git(repo, "worktree", "add", "-q", "-b", "task/t01", str(wt))
        sub = repo / "src"
        for probe in (repo, sub, wt, wt / "src"):
            resolved = self.resolver.resolve(probe)
            self.assertIsNotNone(resolved, f"failed to resolve from {probe}")
            self.assertEqual(resolved.repo_root, repo)
            self.assertEqual(resolved.profile, "external-home")
            self.assertEqual(resolved.harness_home, ext_home)

        self.assertTrue(self.resolver.unregister_project(repo))
        self.assertFalse(self.resolver.unregister_project(repo))
        self.assertEqual(self.resolver.list_projects(), [])
        self.assertIsNone(self.resolver.resolve(repo))

    def test_moved_repo_resolves_via_origin_remote_fingerprint(self) -> None:
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "--bare", "-q", "-b", "main", str(origin))
        repo_a = init_repo(self.tmp / "location-a")
        git(repo_a, "remote", "add", "origin", str(origin))

        cfg = lay.default_config_for_profile(repo_a, "external-home", xdg_data_home=self.xdg_data)
        ext_home = pathlib.Path(cfg["storage"]["harness_home"])
        atomic_write_json(ext_home / "config.json", cfg)
        entry = self.resolver.register_project(repo_a, harness_home=ext_home, profile="external-home")
        self.assertEqual(len(entry["remote_fingerprint"]), 64)

        # Move the repository directory to a completely different path.
        repo_b = self.tmp / "moved" / "location-b"
        repo_b.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(repo_a), str(repo_b))

        resolved = self.resolver.resolve(repo_b)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.repo_root, repo_b.resolve())
        self.assertEqual(resolved.profile, "external-home")
        self.assertEqual(resolved.harness_home, ext_home)

    def test_moved_repo_without_remote_resolves_via_root_commit_fingerprint(self) -> None:
        repo_a = init_repo(self.tmp / "local-only-a")
        root_sha = git(repo_a, "rev-list", "--max-parents=0", "--reverse", "HEAD").splitlines()[0]
        self.assertEqual(lay.compute_remote_fingerprint(repo_a), root_sha)

        cfg = lay.default_config_for_profile(repo_a, "external-home", xdg_data_home=self.xdg_data)
        ext_home = pathlib.Path(cfg["storage"]["harness_home"])
        atomic_write_json(ext_home / "config.json", cfg)
        self.resolver.register_project(repo_a, harness_home=ext_home, profile="external-home")

        repo_b = self.tmp / "local-only-b"
        shutil.move(str(repo_a), str(repo_b))

        resolved = self.resolver.resolve(repo_b)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.repo_root, repo_b.resolve())
        self.assertEqual(resolved.harness_home, ext_home)

    def test_legacy_v1_fallback(self) -> None:
        repo = init_repo(self.tmp / "legacy-v1")
        atomic_write_json(repo / ".harness" / "governance.json", {
            "protected_branch": "develop",
            "guarded_paths": ["pkg/**"],
        })
        resolved = self.resolver.resolve(repo)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.profile, "in-repo-tracked")
        self.assertEqual(resolved.config["governance"]["protected_branch"], "develop")
        self.assertEqual(resolved.config["governance"]["guarded_paths"], ["pkg/**"])

    def test_env_var_xdg_resolution(self) -> None:
        repo = init_repo(self.tmp / "env-app")
        env = {"XDG_CONFIG_HOME": str(self.xdg_cfg), "XDG_DATA_HOME": str(self.xdg_data)}
        resolver = lay.ProjectResolver(env=env)
        self.assertEqual(resolver.registry_path, self.xdg_cfg / "agent-harness" / "projects.json")
        cfg = lay.default_config_for_profile(repo, "external-home", xdg_data_home=resolver.xdg_data_home)
        ext_home = pathlib.Path(cfg["storage"]["harness_home"])
        atomic_write_json(ext_home / "config.json", cfg)
        resolver.register_project(repo, harness_home=ext_home, profile="external-home")
        self.assertEqual(resolver.resolve(repo).harness_home, ext_home)


# ---------------------------------------------------------------------------
# 3. `.git/info/exclude` & Zero-Status Stealth Checks
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class GitInfoExcludeAndStealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.xdg_cfg = self.tmp / "xdg_config"
        self.xdg_data = self.tmp / "xdg_data"
        self.repo = init_repo(self.tmp / "stealth-repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_in_repo_untracked_leaves_zero_git_status_and_never_touches_gitignore(self) -> None:
        exclude_path = lay.git_info_exclude_path(self.repo)
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        exclude_path.write_text("# user rule\n*.local-tmp\n", encoding="utf-8")

        lay.ensure_git_info_exclude(self.repo)
        # Idempotent second call must not duplicate block.
        lay.ensure_git_info_exclude(self.repo)
        content = exclude_path.read_text(encoding="utf-8")
        self.assertEqual(content.count(lay.EXCLUDE_BLOCK_START), 1)
        self.assertEqual(content.count(lay.EXCLUDE_BLOCK_END), 1)
        self.assertIn("*.local-tmp", content)
        self.assertEqual(
            lay.read_managed_git_excludes(self.repo),
            list(lay.UNTRACKED_DEFAULT_EXCLUDES),
        )

        # Populate all harness files inside the repo.
        cfg = lay.default_config_for_profile(self.repo, "in-repo-untracked", xdg_data_home=self.xdg_data)
        atomic_write_json(self.repo / ".harness" / "config.json", cfg)
        atomic_write_json(self.repo / ".harness" / "governance.json", {"protected_branch": "main"})
        write(self.repo, ".harness/tasks/T01.md", "---\nid: T01\n---\n")
        write(self.repo, ".harness/docs/plan.md", "# plan\n")
        write(self.repo, ".harness/state/ledger.jsonl", "{}\n")
        write(self.repo, ".worktrees/T01/temp.txt", "wt\n")
        write(self.repo, "CLAUDE.local.md", "# local notes\n")

        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

        # Removing managed block preserves user rule.
        self.assertTrue(lay.remove_git_info_exclude(self.repo))
        self.assertFalse(lay.remove_git_info_exclude(self.repo))
        cleaned = exclude_path.read_text(encoding="utf-8")
        self.assertNotIn(lay.EXCLUDE_BLOCK_START, cleaned)
        self.assertIn("*.local-tmp", cleaned)

    def test_external_home_leaves_zero_git_status_and_zero_repo_files(self) -> None:
        before_entries = sorted(p.name for p in self.repo.iterdir())
        cfg = lay.default_config_for_profile(self.repo, "external-home", xdg_data_home=self.xdg_data)
        layout = lay.layout_from_config(self.repo, cfg, xdg_data_home=self.xdg_data)
        atomic_write_json(layout.config_path, cfg)
        write(layout.tasks_dir, "T01.md", "---\nid: T01\n---\n")
        write(layout.docs_dir, "arch.md", "# arch\n")
        git(self.repo, "worktree", "add", "-q", "-b", "task/t01", str(layout.worktrees_dir / "T01"))

        lay.register_project(
            self.repo,
            harness_home=layout.harness_home,
            profile="external-home",
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )

        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), before_entries)
        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")


# ---------------------------------------------------------------------------
# 4. Security Extensions: External Ledger, Git Notes, Enforcement Modes
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class SecurityExtensionsTests(unittest.TestCase):
    OWNED = ["src/feature/**"]

    def setUp(self) -> None:
        for k, v in GIT_ENV.items():
            os.environ.setdefault(k, v)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.repo = init_repo(self.tmp / "repo")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.gov = {
            "protected_branch": "main",
            "audit_since": self.base,
            "guarded_paths": ["src/**"],
            "orchestrator_paths": ["docs/plans/**"],
            "exemptions": [],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _merge_branch(self, branch: str, files: dict[str, str], subject: str) -> str:
        git(self.repo, "checkout", "-q", "-b", branch)
        for rel, body in files.items():
            write(self.repo, rel, body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", f"work on {branch}")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "--no-ff", "-q", branch, "-m", subject)
        return git(self.repo, "rev-parse", "HEAD")

    def test_external_ledger_crud_and_audit(self) -> None:
        ledger = self.tmp / "state" / "ledger.jsonl"
        self.assertEqual(sec.load_external_ledger(ledger), [])
        self.assertEqual(sec.ledger_by_commit(ledger), {})

        merge_sha = self._merge_branch("task/v2-01", {"src/feature/x.py": "ok\n"}, "Merge task/v2-01: stealth")
        tree_sha = git(self.repo, "rev-parse", f"{merge_sha}^{{tree}}")
        # Commit message itself has ZERO Harness-* trailers!
        self.assertNotIn("Harness-Task", git(self.repo, "log", "-1", "--format=%B", merge_sha))

        tasks = {"V2-01": {"status": "merged", "merge_commit": merge_sha, "owned_paths": self.OWNED}}

        # Without ledger entry, external-ledger audit flags spoofed_merge.
        findings_missing = sec.audit_history(
            self.repo, self.gov, tasks, trailer_mode="external-ledger", ledger_path=ledger
        )
        self.assertEqual([f.code for f in findings_missing], ["spoofed_merge"])

        # Record ledger entry -> audit passes in a SINGLE git log call!
        sec.record_external_ledger(
            ledger,
            commit_sha=merge_sha,
            task_id="V2-01",
            tree_sha=tree_sha,
            receipt_hmac="a" * 64,
            capability="L4",
            extra={"profile": "in-repo-untracked"},
        )
        entries = sec.load_external_ledger(ledger)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["extra"]["profile"], "in-repo-untracked")
        self.assertEqual(sec.ledger_by_commit(ledger)[merge_sha.lower()]["task_id"], "V2-01")

        counter = CountingGit()
        findings = sec.audit_history(
            self.repo, self.gov, tasks, trailer_mode="external-ledger", ledger_path=ledger, git=counter
        )
        self.assertEqual(findings, [])
        self.assertEqual(len(counter.calls), 1)

        # Out-of-bounds merge is still caught in external-ledger mode.
        bad_sha = self._merge_branch(
            "task/v2-02",
            {"src/feature/y.py": "ok\n", "src/app.py": "sneaky\n"},
            "Merge task/v2-02: oob",
        )
        sec.record_external_ledger(ledger, commit_sha=bad_sha, task_id="V2-02")
        tasks["V2-02"] = {"status": "merged", "merge_commit": bad_sha, "owned_paths": self.OWNED}
        findings_oob = sec.audit_history(
            self.repo, self.gov, tasks, trailer_mode="external-ledger", ledger_path=ledger
        )
        self.assertEqual([f.code for f in findings_oob], ["merge_out_of_bounds"])
        self.assertEqual(findings_oob[0].paths, ("src/app.py",))

    def test_git_notes_read_write_and_audit(self) -> None:
        merge_sha = self._merge_branch("task/t42", {"src/feature/z.py": "ok\n"}, "Merge task/t42: notes")
        tasks = {"T42": {"status": "merged", "merge_commit": merge_sha, "owned_paths": self.OWNED}}

        self.assertEqual(sec.read_git_note(self.repo, merge_sha), {})
        findings_missing = sec.audit_history(self.repo, self.gov, tasks, trailer_mode="git-notes")
        self.assertEqual([f.code for f in findings_missing], ["spoofed_merge"])

        sec.write_git_note(
            self.repo,
            merge_sha,
            {"Harness-Task": "T42", "Harness-Capability": "L3"},
        )
        note = sec.read_git_note(self.repo, merge_sha)
        self.assertEqual(note["Harness-Task"], "T42")
        self.assertEqual(note["Harness-Capability"], "L3")

        findings = sec.audit_history(self.repo, self.gov, tasks, trailer_mode="git-notes")
        self.assertEqual(findings, [])

    def test_advisory_and_scoped_enforcement_in_audit_and_guard(self) -> None:
        write(self.repo, "src/app.py", "direct edit\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "direct")

        strict_findings = sec.audit_history(self.repo, self.gov, {}, enforcement="strict")
        self.assertEqual(len(strict_findings), 1)
        self.assertEqual(strict_findings[0].severity, "error")

        advisory_findings = sec.audit_history(self.repo, self.gov, {}, enforcement="advisory")
        self.assertEqual(len(advisory_findings), 1)
        self.assertEqual(advisory_findings[0].code, "direct_commit")
        self.assertEqual(advisory_findings[0].severity, "warning")

        events = self.tmp / "events.jsonl"
        allowed_adv, offending_adv = sec.guard_direct_commit(
            ["src/app.py", "README.md"], self.gov, env={}, events_path=events, branch="main", actor="dev",
            enforcement="advisory",
        )
        self.assertTrue(allowed_adv)
        self.assertEqual(offending_adv, ["src/app.py"])
        ev = json.loads(events.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(ev["event"], "direct_commit_advisory")
        self.assertEqual(ev["files"], ["src/app.py"])

        # Advisory works even without events_path.
        self.assertEqual(
            sec.guard_direct_commit(["src/app.py"], self.gov, env={}, enforcement="advisory"),
            (True, ["src/app.py"]),
        )

        # Scoped blocks guarded paths and allows unguarded paths.
        self.assertEqual(
            sec.guard_direct_commit(["src/app.py"], self.gov, env={}, enforcement="scoped"),
            (False, ["src/app.py"]),
        )
        self.assertEqual(
            sec.guard_direct_commit(["README.md"], self.gov, env={}, enforcement="scoped"),
            (True, []),
        )


# ---------------------------------------------------------------------------
# 5. GitBranchLeaseCoordinator: `lease_sync="local-only"` & `trailer_mode`
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class LocalOnlyLeaseAndTrailerModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "--bare", "-q", "-b", "main", str(self.origin))
        seed = init_repo(self.tmp / "seed")
        git(seed, "remote", "add", "origin", str(self.origin))
        git(seed, "push", "-q", "origin", "main")
        self.initial_origin_main = git(self.origin, "rev-parse", "main")
        self.clone = self.tmp / "work"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.clone))
        git(self.clone, "config", "user.name", "test")
        git(self.clone, "config", "user.email", "test@example.com")
        self.clock = _Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_from_uri_parses_lease_sync_and_local_only(self) -> None:
        reg = PluginRegistry()
        c1 = reg.create_coordinator("git://origin?lease_sync=local-only", root=self.clone)
        self.assertIsInstance(c1, GitBranchLeaseCoordinator)
        self.assertEqual(c1.lease_sync, "local-only")
        self.assertFalse(c1.online)

        c2 = reg.create_coordinator("git://origin?local_only=1", root=self.clone)
        self.assertEqual(c2.lease_sync, "local-only")
        self.assertFalse(c2.online)

        c3 = reg.create_coordinator("git://origin", root=self.clone)
        self.assertEqual(c3.lease_sync, "remote")
        self.assertTrue(c3.online)

        with self.assertRaises(ProviderConfigError):
            GitBranchLeaseCoordinator(self.clone, lease_sync="invalid")

    def test_local_only_never_pushes_to_real_bare_remote_and_omits_trailers(self) -> None:
        coord = GitBranchLeaseCoordinator(self.clone, lease_sync="local-only", clock=self.clock)
        self.assertFalse(coord.online)

        coord.reserve("T1", "agent-1")
        coord.claim("T1", "agent-1")
        wt = self.tmp / "wt-t1"
        git(self.clone, "worktree", "add", "-q", str(wt), task_branch("T1"))
        write(wt, "src/feature.py", "stealth = True\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "feat: stealth work")

        coord.heartbeat("T1", "agent-1", increment_iteration=True, note="testing")
        receipt = VerificationReceipt(
            task_id="T1", agent_id="agent-1", attempt=1, verified_at="2026-12-01T12:00:00Z",
            head_sha=git(wt, "rev-parse", "HEAD"), tree_sha=git(wt, "rev-parse", "HEAD^{tree}"),
            commands=("true",), passed=True, exit_codes=(0,), hmac_sha256="f" * 64,
        )
        coord.mark_verified("T1", "agent-1", receipt)

        merge_sha = coord.merge_task(
            "T1", title="Stealth feature", capability="L4", receipt=receipt, trailer_mode="external-ledger"
        )
        self.assertEqual(git(self.clone, "rev-parse", "main"), merge_sha)
        self.assertTrue((self.clone / "src" / "feature.py").is_file())

        # Merge commit has ZERO Harness-* trailers in external-ledger mode.
        merge_msg = git(self.clone, "log", "-1", "--format=%B", merge_sha)
        self.assertEqual(parse_trailers(merge_msg), {})
        self.assertNotIn("Harness-", merge_msg)

        # Release of another local task with preserve_work=False also never touches origin.
        coord.claim("T2", "agent-2")
        coord.release("T2", "agent-2", preserve_work=False)

        # Bare remote origin MUST have ZERO pushed task branches and unchanged main!
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.initial_origin_main)
        self.assertEqual(git(self.origin, "for-each-ref", "refs/heads/task/"), "")

    def test_merge_task_rejects_invalid_trailer_mode(self) -> None:
        coord = GitBranchLeaseCoordinator(self.clone, lease_sync="local-only", clock=self.clock)
        coord.claim("T3", "a")
        receipt = VerificationReceipt(
            task_id="T3", agent_id="a", attempt=1, verified_at="2026-12-01T12:00:00Z",
            head_sha="a" * 40, tree_sha="b" * 40, commands=("true",), passed=True, exit_codes=(0,),
        )
        coord.mark_verified("T3", "a", receipt)
        with self.assertRaises(ProviderConfigError):
            coord.merge_task("T3", receipt=receipt, trailer_mode="bogus")


# ---------------------------------------------------------------------------
# 6. Reversible `migrate_storage` (Dry-Run & Round-Trip Migrations)
# ---------------------------------------------------------------------------


@unittest.skipUnless(shutil.which("git"), "git required")
class MigrateStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.xdg_cfg = self.tmp / "xdg_config"
        self.xdg_data = self.tmp / "xdg_data"
        self.repo = init_repo(self.tmp / "migrate-app")
        self.resolver = lay.ProjectResolver(xdg_config_home=self.xdg_cfg, xdg_data_home=self.xdg_data)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_untracked_project(self) -> lay.ProjectLayout:
        cfg = lay.default_config_for_profile(
            self.repo, "in-repo-untracked", enforcement="scoped", guarded_paths=["src/**"],
            xdg_data_home=self.xdg_data,
        )
        layout = lay.layout_from_config(self.repo, cfg, xdg_data_home=self.xdg_data)
        lay.ensure_git_info_exclude(self.repo)
        atomic_write_json(layout.config_path, cfg)
        atomic_write_json(layout.governance_path, {"protected_branch": "main", "guarded_paths": ["src/**"]})
        write(layout.workflows_dir, "feature.json", '{"workflow_id": "feature"}\n')
        write(layout.tasks_dir, "T01.md", "---\nid: T01\ntitle: First\n---\nBody\n")
        write(layout.docs_dir, "plans/plan.md", "# Phase A Plan\n")
        sec.record_external_ledger(layout.external_ledger_path, commit_sha="a" * 40, task_id="T01")
        self.resolver.register_project(self.repo, harness_home=layout.harness_home, profile="in-repo-untracked")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        return layout

    def test_dry_run_makes_zero_mutations(self) -> None:
        self._seed_untracked_project()
        ext_target = self.tmp / "dry-run-target"

        plan = lay.migrate_storage(
            self.repo,
            "external-home",
            target_dir=ext_target,
            dry_run=True,
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["from_profile"], "in-repo-untracked")
        self.assertEqual(plan["to_profile"], "external-home")
        self.assertTrue(plan["copied_files"])
        self.assertFalse(ext_target.exists())
        self.assertTrue((self.repo / ".harness" / "config.json").is_file())
        self.assertEqual(self.resolver.resolve(self.repo).profile, "in-repo-untracked")

    def test_roundtrip_untracked_external_home_tracked_hidden_external_docs(self) -> None:
        self._seed_untracked_project()
        ext_home = self.tmp / "ext-home"
        ext_docs = self.tmp / "ext-docs"

        # 1. in-repo-untracked -> external-home
        r1 = lay.migrate_storage(
            self.repo,
            "external-home",
            target_dir=ext_home,
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertFalse(r1["dry_run"])
        self.assertTrue(r1["verified_integrity"])
        self.assertTrue(r1["git_status_clean"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / ".harness").exists())
        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertEqual(lay.read_managed_git_excludes(self.repo), [])

        cur = self.resolver.resolve(self.repo)
        self.assertEqual(cur.profile, "external-home")
        self.assertEqual(cur.harness_home, ext_home)
        self.assertEqual(cur.trailers, "external-ledger")
        self.assertEqual(cur.lease_sync, "local-only")
        self.assertEqual(cur.enforcement, "scoped")
        self.assertTrue((ext_home / "tasks" / "T01.md").is_file())
        self.assertTrue((ext_home / "docs" / "plans" / "plan.md").is_file())
        self.assertTrue((ext_home / "workflows" / "feature.json").is_file())
        self.assertEqual(len(sec.load_external_ledger(cur.external_ledger_path)), 1)

        # 2. external-home -> in-repo-untracked
        r2 = lay.migrate_storage(
            self.repo,
            "in-repo-untracked",
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(r2["verified_integrity"])
        self.assertTrue(r2["git_status_clean"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / ".gitignore").exists())
        cur = self.resolver.resolve(self.repo)
        self.assertEqual(cur.profile, "in-repo-untracked")
        self.assertTrue((self.repo / ".harness" / "tasks" / "T01.md").is_file())
        self.assertTrue((self.repo / ".harness" / "docs" / "plans" / "plan.md").is_file())
        self.assertEqual(lay.read_managed_git_excludes(self.repo), list(lay.UNTRACKED_DEFAULT_EXCLUDES))

        # 3. in-repo-untracked -> in-repo-tracked
        r3 = lay.migrate_storage(
            self.repo,
            "in-repo-tracked",
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(r3["verified_integrity"])
        cur = self.resolver.resolve(self.repo)
        self.assertEqual(cur.profile, "in-repo-tracked")
        self.assertEqual(cur.trailers, "commit")
        self.assertEqual(cur.lease_sync, "remote")
        self.assertTrue((self.repo / "docs" / "tasks" / "T01.md").is_file())
        self.assertTrue((self.repo / "docs" / "plans" / "plan.md").is_file())
        self.assertEqual(lay.read_managed_git_excludes(self.repo), [])

        # 4. in-repo-tracked -> in-repo-hidden (must NOT nest docs/tasks under .harness/docs/tasks!)
        r4 = lay.migrate_storage(
            self.repo,
            "in-repo-hidden",
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(r4["verified_integrity"])
        cur = self.resolver.resolve(self.repo)
        self.assertEqual(cur.profile, "in-repo-hidden")
        self.assertTrue((self.repo / ".harness" / "tasks" / "T01.md").is_file())
        self.assertTrue((self.repo / ".harness" / "docs" / "plans" / "plan.md").is_file())
        self.assertFalse((self.repo / ".harness" / "docs" / "tasks").exists())

        # 5. in-repo-hidden -> external-docs
        r5 = lay.migrate_storage(
            self.repo,
            "external-docs",
            docs_dir=ext_docs,
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(r5["verified_integrity"])
        cur = self.resolver.resolve(self.repo)
        self.assertEqual(cur.profile, "external-docs")
        self.assertEqual(cur.docs_dir, ext_docs)
        self.assertTrue((ext_docs / "tasks" / "T01.md").is_file())
        self.assertTrue((ext_docs / "plans" / "plan.md").is_file())

    def test_migrate_from_tracked_to_stealth_reports_previously_tracked_files(self) -> None:
        cfg = lay.default_config_for_profile(self.repo, "in-repo-tracked", xdg_data_home=self.xdg_data)
        atomic_write_json(self.repo / ".harness" / "config.json", cfg)
        write(self.repo, "docs/tasks/T01.md", "---\nid: T01\n---\n")
        write(self.repo, "docs/plans/p.md", "# plan\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "track harness files")

        ext_home = self.tmp / "stealth-out"
        res = lay.migrate_storage(
            self.repo,
            "external-home",
            target_dir=ext_home,
            include_docs=False,
            xdg_config_home=self.xdg_cfg,
            xdg_data_home=self.xdg_data,
        )
        self.assertTrue(res["verified_integrity"])
        self.assertIn(".harness/config.json", res["previously_tracked_files"])
        self.assertIn("docs/tasks/T01.md", res["previously_tracked_files"])
        # Because include_docs=False, docs/plans/p.md was not copied.
        self.assertTrue((ext_home / "tasks" / "T01.md").is_file())
        self.assertFalse((ext_home / "docs" / "plans" / "p.md").exists())

    def test_migrate_unconfigured_repo_raises(self) -> None:
        with self.assertRaises(HarnessError):
            lay.migrate_storage(
                self.repo, "external-home", xdg_config_home=self.xdg_cfg, xdg_data_home=self.xdg_data
            )


if __name__ == "__main__":
    unittest.main()
