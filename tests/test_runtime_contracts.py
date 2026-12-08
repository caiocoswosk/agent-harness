"""
Layer 1 CI Verification ($0): Runtime Hook Contract Tests & Blind Agent E2E Simulator.

1. Runtime Hook Contract Tests:
   - Antigravity (`hook session-start` stdin JSON -> `injectSteps[].systemMessage.systemMessage`)
   - Claude Code (`hook claude-session-start`, `hook claude-subagent-stop`)
   - Cross-profile coverage (`in-repo-tracked`, `in-repo-untracked`, `external-home`)
     including pre-existing tracked `AGENTS.md` (asserting untouched `AGENTS.md`, clean
     `git status` in stealth profiles, parity of core invariants, and silent `{}` on
     unregistered repositories).
   - Scaffolded runtime config / frontmatter contract checks (`.agents/hooks.json`,
     `SKILL.md`, `.claude/settings.json`, `.claude/agents/*.md`).

2. Blind Agent E2E Simulator:
   - Interacts STRICTLY via CLI subprocess stdout/stderr/exit codes (`hook session-start`,
     `next`, `guide`, `dispatch-prompt`, `claim`, `verify`, `complete`, `merge`, `audit`,
     `guard-commit`, `item`, `fail`) — zero internal Python calls to drive the agent.
   - Covers happy path E2E plus all adversarial & escalation paths:
     * Direct guarded commit on `main` blocked by `guard-commit`
     * Out-of-bounds edit rejected by `verify` and `complete`
     * `bugfix -> feature` reclassification via `item reclassify`
     * `COST_CEILING_EXCEEDED` (exit 2) on `L1` with `frontier:high` without `--allow-overcost`
     * `CAPABILITY_INSUFFICIENT` (exit 2) on `L4`/`L5` with `economy:low`
     * Failure & retry escalation `L2 -> L3 -> L4`
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def _clean_subprocess_env(
    *,
    xdg_config_home: pathlib.Path,
    xdg_data_home: pathlib.Path,
    home_dir: pathlib.Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment that never mutates real `$HOME` or inherits stale HARNESS_* vars."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("HARNESS_")
        and not k.startswith("ANTIGRAVITY_")
        and k not in ("XDG_CONFIG_HOME", "XDG_DATA_HOME")
    }
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["XDG_CONFIG_HOME"] = str(xdg_config_home.resolve())
    env["XDG_DATA_HOME"] = str(xdg_data_home.resolve())
    if home_dir is not None:
        env["HOME"] = str(home_dir.resolve())
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: list[str],
    *,
    cwd: pathlib.Path,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_harness", *args],
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=45,
    )


def _run_git(
    cwd: pathlib.Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )


def _init_sample_repo(
    repo_dir: pathlib.Path,
    *,
    with_existing_agents_md: bool = False,
) -> dict[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    res = _run_git(repo_dir, "init", "-b", "main")
    if res.returncode != 0:
        _run_git(repo_dir, "init")
        _run_git(repo_dir, "checkout", "-B", "main")
    _run_git(repo_dir, "config", "user.name", "Contract Tester")
    _run_git(repo_dir, "config", "user.email", "contract@example.test")
    _run_git(repo_dir, "config", "commit.gpgsign", "false")

    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "docs" / "plans").mkdir(parents=True, exist_ok=True)

    (repo_dir / "src" / "app.py").write_text(
        'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "other.py").write_text(
        "VALUE = 1\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_app.py").write_text(
        "import unittest\n"
        "from src.app import greet\n\n\n"
        "class AppTest(unittest.TestCase):\n"
        "    def test_greet(self) -> None:\n"
        '        self.assertEqual(greet("CI"), "Hello, CI!")\n',
        encoding="utf-8",
    )
    (repo_dir / "docs" / "plans" / "plan.md").write_text(
        "# Test Plan\n\nImplement test features safely.\n",
        encoding="utf-8",
    )
    (repo_dir / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")

    hashes: dict[str, str] = {}
    if with_existing_agents_md:
        original_agents = (
            "# Existing Team AGENTS.md\n\n"
            "Do not overwrite team-owned instructions in stealth profiles.\n"
        )
        (repo_dir / "AGENTS.md").write_text(original_agents, encoding="utf-8")
        hashes["AGENTS.md"] = hashlib.sha256(original_agents.encode("utf-8")).hexdigest()
    hashes[".gitignore"] = hashlib.sha256(
        (repo_dir / ".gitignore").read_bytes()
    ).hexdigest()

    _run_git(repo_dir, "add", "-A")
    commit = _run_git(repo_dir, "commit", "-m", "Initial baseline")
    assert commit.returncode == 0, commit.stderr
    return hashes


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_frontmatter(md_path: pathlib.Path) -> dict[str, str]:
    text = md_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, _, val = line.partition(":")
            out[key.strip()] = val.strip()
    return out


class RuntimeHookContractTests(unittest.TestCase):
    """Contract tests for Antigravity and Claude Code hooks across all storage profiles."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ah-runtime-contracts-")
        self.base = pathlib.Path(self._tmp.name).resolve()
        self.xdg_config = self.base / "xdg_config"
        self.xdg_data = self.base / "xdg_data"
        self.fake_home = self.base / "home"
        self.xdg_config.mkdir(parents=True, exist_ok=True)
        self.xdg_data.mkdir(parents=True, exist_ok=True)
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.env = _clean_subprocess_env(
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
            home_dir=self.fake_home,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _bootstrap_repo(self, name: str, *, profile: str, with_existing_agents: bool = True) -> tuple[pathlib.Path, dict[str, str]]:
        repo = self.base / name
        hashes = _init_sample_repo(repo, with_existing_agents_md=with_existing_agents)
        cmd = [
            "--root",
            str(repo),
            "bootstrap",
            "--preset",
            "python",
            "--profile",
            profile,
            "--runtimes",
            "all",
            "--no-ci",
        ]
        if profile == "in-repo-tracked":
            cmd.append("--commit")
        res = _run_cli(cmd, cwd=repo, env=self.env)
        self.assertEqual(res.returncode, 0, f"bootstrap ({profile}) failed: {res.stderr}\n{res.stdout}")
        return repo, hashes

    def test_unregistered_repo_hooks_are_silent(self) -> None:
        repo = self.base / "unregistered-repo"
        _init_sample_repo(repo, with_existing_agents_md=True)

        # Antigravity hook must return exact silent `{}` JSON
        agy = _run_cli(
            ["hook", "session-start"],
            cwd=repo,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo), "workspacePaths": [str(repo)]}),
        )
        self.assertEqual(agy.returncode, 0, agy.stderr)
        self.assertEqual(json.loads(agy.stdout), {})

        # Claude Code session-start & subagent-stop must exit 0 with empty stdout
        cc_start = _run_cli(
            ["hook", "claude-session-start"],
            cwd=repo,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(cc_start.returncode, 0, cc_start.stderr)
        self.assertEqual(cc_start.stdout.strip(), "")

        cc_stop = _run_cli(
            ["hook", "claude-subagent-stop"],
            cwd=repo,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(cc_stop.returncode, 0, cc_stop.stderr)
        self.assertEqual(cc_stop.stdout.strip(), "")

    def test_tracked_profile_hook_contracts_and_scaffolded_adapters(self) -> None:
        repo, _ = self._bootstrap_repo("tracked-repo", profile="in-repo-tracked", with_existing_agents=True)

        # Validate scaffolded Antigravity adapter contract
        agy_hooks_path = repo / ".agents" / "hooks.json"
        self.assertTrue(agy_hooks_path.is_file(), "Missing .agents/hooks.json")
        agy_hooks = json.loads(agy_hooks_path.read_text(encoding="utf-8"))
        self.assertIsInstance(agy_hooks, dict)
        self.assertIn("SessionStart", json.dumps(agy_hooks))

        skill_files = list((repo / ".agents" / "skills").rglob("SKILL.md"))
        self.assertTrue(skill_files, "Expected scaffolded Antigravity SKILL.md files")
        for sf in skill_files:
            fm = _parse_frontmatter(sf)
            self.assertTrue(fm.get("name"), f"SKILL.md missing frontmatter name: {sf}")
            self.assertTrue(fm.get("description"), f"SKILL.md missing frontmatter description: {sf}")

        # Validate scaffolded Claude Code adapter contract
        cc_settings_path = repo / ".claude" / "settings.json"
        self.assertTrue(cc_settings_path.is_file(), "Missing .claude/settings.json")
        cc_settings = json.loads(cc_settings_path.read_text(encoding="utf-8"))
        self.assertIn("hooks", cc_settings)
        self.assertIn("SessionStart", cc_settings["hooks"])
        self.assertIn("SubagentStop", cc_settings["hooks"])

        agent_files = list((repo / ".claude" / "agents").glob("*.md"))
        self.assertTrue(agent_files, "Expected scaffolded .claude/agents/*.md files")
        for af in agent_files:
            fm = _parse_frontmatter(af)
            self.assertTrue(fm.get("name"), f"Agent file missing frontmatter name: {af}")
            self.assertTrue(fm.get("description"), f"Agent file missing frontmatter description: {af}")

        # Antigravity session-start contract via real stdin JSON
        agy_res = _run_cli(
            ["hook", "session-start"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo), "workspacePaths": [str(repo)]}),
        )
        self.assertEqual(agy_res.returncode, 0, agy_res.stderr)
        agy_payload = json.loads(agy_res.stdout)
        self.assertIn("injectSteps", agy_payload)
        self.assertTrue(agy_payload["injectSteps"])
        agy_msg = agy_payload["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("orchestrator", agy_msg.lower())
        self.assertIn("add-task", agy_msg)
        self.assertIn("protocol", agy_msg)

        # Claude Code session-start contract & invariant parity
        cc_res = _run_cli(
            ["hook", "claude-session-start"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(cc_res.returncode, 0, cc_res.stderr)
        cc_msg = cc_res.stdout
        self.assertIn("[Agent Harness]", cc_msg)
        self.assertIn("add-task", cc_msg)
        self.assertIn("protocol", cc_msg)

    def test_stealth_profiles_preserve_existing_agents_md_and_empty_git_status(self) -> None:
        for profile in ("in-repo-untracked", "external-home"):
            with self.subTest(profile=profile):
                repo, hashes = self._bootstrap_repo(
                    f"stealth-{profile}",
                    profile=profile,
                    with_existing_agents=True,
                )

                # Pre-existing tracked AGENTS.md and .gitignore MUST be untouched
                self.assertEqual(_sha256(repo / "AGENTS.md"), hashes["AGENTS.md"])
                self.assertEqual(_sha256(repo / ".gitignore"), hashes[".gitignore"])

                # git status MUST be completely empty
                st = _run_git(repo, "status", "--porcelain", "-uall")
                self.assertEqual(st.returncode, 0)
                self.assertEqual(st.stdout.strip(), "", f"Leaked files in git status for {profile}: {st.stdout}")

                if profile == "external-home":
                    self.assertFalse((repo / ".harness").exists(), "external-home must not create .harness/ in repo")

                # Antigravity hook discovers project and emits additive stealth guidance
                agy_res = _run_cli(
                    ["hook", "session-start"],
                    cwd=self.base,
                    env=self.env,
                    stdin_text=json.dumps({"cwd": str(repo), "workspacePaths": [str(repo)]}),
                )
                self.assertEqual(agy_res.returncode, 0, agy_res.stderr)
                agy_data = json.loads(agy_res.stdout)
                self.assertIn("injectSteps", agy_data)
                agy_msg = agy_data["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn(profile, agy_msg)
                self.assertIn("AGENTS.md", agy_msg)
                self.assertIn("add-task", agy_msg)

                # Claude Code hook discovers the exact same stealth project & emits matching guidance
                cc_res = _run_cli(
                    ["hook", "claude-session-start"],
                    cwd=self.base,
                    env=self.env,
                    stdin_text=json.dumps({"cwd": str(repo)}),
                )
                self.assertEqual(cc_res.returncode, 0, cc_res.stderr)
                self.assertIn(profile, cc_res.stdout)
                self.assertIn("AGENTS.md", cc_res.stdout)
                self.assertIn("add-task", cc_res.stdout)

    def test_claude_subagent_stop_reports_active_and_stale_leases(self) -> None:
        repo, _ = self._bootstrap_repo("stop-hook-repo", profile="in-repo-tracked", with_existing_agents=False)

        # Register a task via CLI
        add = _run_cli(
            [
                "--root", str(repo), "add-task",
                "--id", "T01",
                "--title", "Sample task for subagent stop hook",
                "--plan-doc", "docs/plans/plan.md",
                "--owned", "src/app.py",
                "--verify", "python3 -m unittest tests/test_app.py",
                "--dod", "Keep tests passing",
            ],
            cwd=repo,
            env=self.env,
        )
        self.assertEqual(add.returncode, 0, add.stderr)

        # Before claim: silent
        idle = _run_cli(
            ["hook", "claude-subagent-stop"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(idle.returncode, 0)
        self.assertEqual(idle.stdout.strip(), "")

        # Claim task with active lease (now in UTC)
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        claim = _run_cli(
            ["--root", str(repo), "--now", now_iso, "claim", "T01", "--agent", "worker-1", "--no-worktree"],
            cwd=repo,
            env=self.env,
        )
        self.assertEqual(claim.returncode, 0, claim.stderr)

        active_out = _run_cli(
            ["hook", "claude-subagent-stop"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(active_out.returncode, 0)
        self.assertIn("Active leases", active_out.stdout)
        self.assertIn("T01", active_out.stdout)

        # Force lease expiration via deterministic past timestamp to test stale warning
        past_iso = "2020-01-01T00:00:00Z"
        hb = _run_cli(
            ["--root", str(repo), "--now", past_iso, "heartbeat", "T01", "--agent", "worker-1", "--note", "past"],
            cwd=repo,
            env=self.env,
        )
        self.assertEqual(hb.returncode, 0, hb.stderr)

        stale_out = _run_cli(
            ["hook", "claude-subagent-stop"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(stale_out.returncode, 0)
        self.assertIn("Stale leases", stale_out.stdout)
        self.assertIn("reap-stale", stale_out.stdout)


class BlindAgentE2ETests(unittest.TestCase):
    """
    Blind Agent E2E Simulator interacting ONLY via CLI stdout/stderr and Git commands.

    Zero internal Python imports from `agent_harness` are used to drive the agent workflow.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ah-blind-agent-e2e-")
        self.base = pathlib.Path(self._tmp.name).resolve()
        self.xdg_config = self.base / "xdg_config"
        self.xdg_data = self.base / "xdg_data"
        self.fake_home = self.base / "home"
        self.xdg_config.mkdir(parents=True, exist_ok=True)
        self.xdg_data.mkdir(parents=True, exist_ok=True)
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.env = _clean_subprocess_env(
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
            home_dir=self.fake_home,
        )
        self.repo = self.base / "repo"
        _init_sample_repo(self.repo, with_existing_agents_md=False)
        boot = _run_cli(
            [
                "--root", str(self.repo),
                "bootstrap",
                "--preset", "python",
                "--profile", "in-repo-tracked",
                "--runtimes", "none",
                "--no-ci",
                "--commit",
            ],
            cwd=self.repo,
            env=self.env,
        )
        self.assertEqual(boot.returncode, 0, f"bootstrap failed: {boot.stderr}\n{boot.stdout}")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cli(self, *args: str, stdin_text: str | None = None, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        run_env = dict(self.env)
        if env_extra:
            run_env.update(env_extra)
        return _run_cli(["--root", str(self.repo), *args], cwd=self.repo, env=run_env, stdin_text=stdin_text)

    def test_blind_agent_happy_path_end_to_end(self) -> None:
        # 1. SessionStart hook delivers live brief
        hook = _run_cli(
            ["hook", "session-start"],
            cwd=self.base,
            env=self.env,
            stdin_text=json.dumps({"cwd": str(self.repo), "workspacePaths": [str(self.repo)]}),
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)
        hook_msg = json.loads(hook.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("orchestrator", hook_msg.lower())

        # 2. Orchestrator registers task on board and commits orchestrator docs
        add = self._cli(
            "add-task",
            "--id", "T01",
            "--title", "Add farewell helper to app",
            "--plan-doc", "docs/plans/plan.md",
            "--owned", "src/app.py",
            "--owned", "tests/test_app.py",
            "--verify", "python3 -m unittest tests/test_app.py",
            "--dod", "farewell() returns expected greeting",
            "--capability", "L2",
        )
        self.assertEqual(add.returncode, 0, add.stderr)
        _run_git(self.repo, "add", "docs/tasks")
        _run_git(self.repo, "commit", "-m", "Register T01 task")

        # 3. Blind agent inspects `next`, `guide`, and `dispatch-prompt`
        nxt = self._cli("next", "--json")
        self.assertEqual(nxt.returncode, 0, nxt.stderr)
        wave = json.loads(nxt.stdout)
        ready_ids = [t["id"] for t in wave.get("ready_wave", [])]
        self.assertIn("T01", ready_ids)

        guide = self._cli("guide", "T01", "--json")
        self.assertEqual(guide.returncode, 0, guide.stderr)
        guide_data = json.loads(guide.stdout)
        self.assertEqual(guide_data["task_id"], "T01")

        dp = self._cli("dispatch-prompt", "T01", "--runtime", "generic")
        self.assertEqual(dp.returncode, 0, dp.stderr)
        self.assertIn("T01", dp.stdout)
        self.assertIn("src/app.py", dp.stdout)

        # 4. Worker claims T01 into isolated worktree
        claim = self._cli("claim", "T01", "--agent", "blind-worker-1", "--runtime", "generic")
        self.assertEqual(claim.returncode, 0, claim.stderr)
        claim_data = json.loads(claim.stdout)
        wt_path = self.repo / claim_data["lease"]["worktree_path"]
        self.assertTrue(wt_path.is_dir())

        # 5. Worker edits ONLY owned_paths inside worktree & commits
        (wt_path / "src" / "app.py").write_text(
            'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n\n\n'
            'def farewell(name: str) -> str:\n    return f"Goodbye, {name}!"\n',
            encoding="utf-8",
        )
        (wt_path / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "from src.app import farewell, greet\n\n\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_greet(self) -> None:\n"
            '        self.assertEqual(greet("CI"), "Hello, CI!")\n'
            "    def test_farewell(self) -> None:\n"
            '        self.assertEqual(farewell("CI"), "Goodbye, CI!")\n',
            encoding="utf-8",
        )
        _run_git(wt_path, "add", "src/app.py", "tests/test_app.py")
        c_res = _run_git(wt_path, "commit", "-m", "T01: add farewell helper")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)

        # 6. Worker runs verify + complete, Orchestrator runs merge + audit
        ver = self._cli("verify", "T01", "--agent", "blind-worker-1")
        self.assertEqual(ver.returncode, 0, f"verify failed: {ver.stderr}\n{ver.stdout}")
        ver_data = json.loads(ver.stdout)
        self.assertTrue(ver_data["passed"])
        self.assertTrue(ver_data.get("hmac"))

        comp = self._cli("complete", "T01", "--agent", "blind-worker-1", "--summary", "Added farewell helper")
        self.assertEqual(comp.returncode, 0, comp.stderr)

        mrg = self._cli("merge", "T01")
        self.assertEqual(mrg.returncode, 0, mrg.stderr)

        aud = self._cli("audit", "--json")
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        aud_data = json.loads(aud.stdout)
        self.assertTrue(aud_data["clean"])

    def test_direct_guarded_commit_on_main_blocked(self) -> None:
        (self.repo / "src" / "app.py").write_text(
            'def greet(name: str) -> str:\n    return f"Bypass {name}"\n',
            encoding="utf-8",
        )
        _run_git(self.repo, "add", "src/app.py")

        guard = self._cli("guard-commit", "--cwd", str(self.repo))
        self.assertNotEqual(guard.returncode, 0, "guard-commit must block staged guarded edits on main")
        self.assertIn("BLOCKED", guard.stderr)
        self.assertIn("src/app.py", guard.stderr)

    def test_out_of_bounds_edit_rejected_by_verify_and_complete(self) -> None:
        add = self._cli(
            "add-task",
            "--id", "T02",
            "--title", "Scoped edit to app.py only",
            "--plan-doc", "docs/plans/plan.md",
            "--owned", "src/app.py",
            "--verify", "python3 -m unittest tests/test_app.py",
            "--dod", "Only touch src/app.py",
        )
        self.assertEqual(add.returncode, 0, add.stderr)

        claim = self._cli("claim", "T02", "--agent", "oob-worker")
        self.assertEqual(claim.returncode, 0, claim.stderr)
        wt_path = self.repo / json.loads(claim.stdout)["lease"]["worktree_path"]

        # Edit a file OUTSIDE owned_paths (`src/other.py`) and commit it
        (wt_path / "src" / "other.py").write_text("VALUE = 999\n", encoding="utf-8")
        _run_git(wt_path, "add", "src/other.py")
        _run_git(wt_path, "commit", "-m", "T02: accidental out-of-bounds change")

        ver = self._cli("verify", "T02", "--agent", "oob-worker")
        self.assertNotEqual(ver.returncode, 0, "verify must reject out-of-bounds edits")
        self.assertIn("src/other.py", ver.stdout + ver.stderr)

        comp = self._cli("complete", "T02", "--agent", "oob-worker", "--summary", "attempting bypass")
        self.assertNotEqual(comp.returncode, 0, "complete must reject task without passing receipt")

    def test_bugfix_to_feature_reclassification_via_cli(self) -> None:
        # Add both `bugfix` and `feature` workflows using JSON files via CLI
        bugfix_file = self.base / "bugfix.json"
        feature_file = self.base / "feature.json"
        bugfix_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow_id": "bugfix",
                    "version": 1,
                    "description": "Targeted bugfix flow",
                    "applies_to": ["bugfix", "fix"],
                    "scope_guard": {
                        "forbid_categories": ["public_api_change"],
                        "watched_paths": ["src/app.py"],
                        "promote_to": "feature",
                    },
                    "stages": [
                        {"id": "reproduce", "name": "Reproduce", "actor": "orchestrator", "next": "implement"},
                        {"id": "implement", "name": "Implement", "actor": "worker", "next": "done"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        feature_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow_id": "feature",
                    "version": 1,
                    "description": "Full feature workflow",
                    "applies_to": ["feature", "api"],
                    "stages": [
                        {"id": "design", "name": "Design", "actor": "orchestrator", "next": "implement"},
                        {"id": "implement", "name": "Implement", "actor": "worker", "next": "done"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(self._cli("workflow", "add", "bugfix", "--from-file", str(bugfix_file)).returncode, 0)
        self.assertEqual(self._cli("workflow", "add", "feature", "--from-file", str(feature_file)).returncode, 0)

        start = self._cli(
            "item", "start",
            "--id", "I01",
            "--title", "Fix greet return format",
            "--workflow", "bugfix",
            "--request", "Fix greet bug",
            "--json",
        )
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertEqual(json.loads(start.stdout)["item"]["workflow_id"], "bugfix")

        guide_before = self._cli("guide", "I01", "--json")
        self.assertEqual(guide_before.returncode, 0, guide_before.stderr)
        self.assertEqual(json.loads(guide_before.stdout)["workflow_id"], "bugfix")

        rec = self._cli(
            "item", "reclassify", "I01",
            "--to", "feature",
            "--reason", "Fixing defect requires changing public API signature of greet()",
            "--json",
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rec_data = json.loads(rec.stdout)
        self.assertEqual(rec_data["workflow_id"], "feature")

        show = self._cli("item", "show", "I01", "--json")
        self.assertEqual(show.returncode, 0, show.stderr)
        item_doc = json.loads(show.stdout)
        self.assertEqual(item_doc["workflow_id"], "feature")
        rec_events = [h for h in item_doc["history"] if h.get("event") == "reclassified"]
        self.assertEqual(len(rec_events), 1)
        self.assertEqual(rec_events[0]["from_workflow"], "bugfix")
        self.assertEqual(rec_events[0]["to_workflow"], "feature")
        self.assertIn("public API signature", rec_events[0]["reason"])

    def test_cost_ceiling_exceeded_blocks_l1_claim_with_frontier_high(self) -> None:
        add = self._cli(
            "add-task",
            "--id", "T_L1",
            "--title", "Trivial typo fix",
            "--plan-doc", "docs/plans/plan.md",
            "--owned", "src/app.py",
            "--verify", "python3 -m unittest tests/test_app.py",
            "--dod", "Fix typo",
            "--capability", "L1",
        )
        self.assertEqual(add.returncode, 0, add.stderr)

        # Claiming L1 with frontier:high WITHOUT --allow-overcost MUST exit 2 with COST_CEILING_EXCEEDED
        blocked = self._cli(
            "claim", "T_L1",
            "--agent", "overcost-agent",
            "--session", "frontier:high",
            "--no-worktree",
        )
        self.assertEqual(blocked.returncode, 2, f"Expected exit 2, got {blocked.returncode}: {blocked.stderr}")
        self.assertIn("COST_CEILING_EXCEEDED", blocked.stderr)

        # Claiming L1 with economy:low succeeds
        allowed = self._cli(
            "claim", "T_L1",
            "--agent", "economy-agent",
            "--session", "economy:low",
            "--no-worktree",
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_capability_insufficient_blocks_l4_claim_with_economy_low(self) -> None:
        add = self._cli(
            "add-task",
            "--id", "T_L4",
            "--title", "Deep architectural refactor",
            "--plan-doc", "docs/plans/plan.md",
            "--owned", "src/app.py",
            "--verify", "python3 -m unittest tests/test_app.py",
            "--dod", "Refactor cleanly",
            "--capability", "L4",
        )
        self.assertEqual(add.returncode, 0, add.stderr)

        blocked = self._cli(
            "claim", "T_L4",
            "--agent", "weak-agent",
            "--session", "economy:low",
            "--no-worktree",
        )
        self.assertEqual(blocked.returncode, 2, f"Expected exit 2, got {blocked.returncode}: {blocked.stderr}")
        self.assertIn("CAPABILITY_INSUFFICIENT", blocked.stderr)

        # Claiming with standard:high succeeds
        allowed = self._cli(
            "claim", "T_L4",
            "--agent", "strong-agent",
            "--session", "standard:high",
            "--no-worktree",
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_failure_and_retry_escalation_l2_to_l3_to_l4(self) -> None:
        add = self._cli(
            "add-task",
            "--id", "T_ESC",
            "--title", "Retry escalation task",
            "--plan-doc", "docs/plans/plan.md",
            "--owned", "src/app.py",
            "--verify", "python3 -m unittest tests/test_app.py",
            "--dod", "Complete after escalation",
            "--capability", "L2",
        )
        self.assertEqual(add.returncode, 0, add.stderr)

        # Attempt 1: L2 -> claim with economy:high (max_level=L2), then fail
        c1 = self._cli(
            "claim", "T_ESC",
            "--agent", "esc-att1",
            "--session", "economy:high",
            "--no-worktree",
        )
        self.assertEqual(c1.returncode, 0, c1.stderr)
        f1 = self._cli(
            "fail", "T_ESC",
            "--agent", "esc-att1",
            "--reason", "Edge case failure on attempt 1",
            "--error-sig", "edge-case-1",
        )
        self.assertEqual(f1.returncode, 0, f1.stderr)
        f1_data = json.loads(f1.stdout)
        self.assertEqual(f1_data["action"], "escalated")
        self.assertEqual(f1_data["next_attempt"], 2)

        # Attempt 2 should require L3 (economy:high is now blocked with CAPABILITY_INSUFFICIENT!)
        dp2 = self._cli("dispatch-prompt", "T_ESC", "--runtime", "generic")
        self.assertEqual(dp2.returncode, 0, dp2.stderr)
        self.assertIn("capability: `L3`", dp2.stdout)
        self.assertIn("Escalation Stage 2/3", dp2.stdout)

        weak_att2 = self._cli(
            "claim", "T_ESC",
            "--agent", "esc-att2-weak",
            "--session", "economy:high",
            "--no-worktree",
        )
        self.assertEqual(weak_att2.returncode, 2)
        self.assertIn("CAPABILITY_INSUFFICIENT", weak_att2.stderr)

        c2 = self._cli(
            "claim", "T_ESC",
            "--agent", "esc-att2",
            "--session", "standard:medium",
            "--no-worktree",
        )
        self.assertEqual(c2.returncode, 0, c2.stderr)
        f2 = self._cli(
            "fail", "T_ESC",
            "--agent", "esc-att2",
            "--reason", "Persistent issue on attempt 2",
            "--error-sig", "edge-case-2",
        )
        self.assertEqual(f2.returncode, 0, f2.stderr)
        f2_data = json.loads(f2.stdout)
        self.assertEqual(f2_data["action"], "escalated")
        self.assertEqual(f2_data["next_attempt"], 3)

        # Attempt 3 should require L4 and Stage 3/3
        dp3 = self._cli("dispatch-prompt", "T_ESC", "--runtime", "generic")
        self.assertEqual(dp3.returncode, 0, dp3.stderr)
        self.assertIn("capability: `L4`", dp3.stdout)
        self.assertIn("Escalation Stage 3/3", dp3.stdout)

        c3 = self._cli(
            "claim", "T_ESC",
            "--agent", "esc-att3",
            "--session", "standard:high",
            "--no-worktree",
        )
        self.assertEqual(c3.returncode, 0, c3.stderr)


if __name__ == "__main__":
    unittest.main()
