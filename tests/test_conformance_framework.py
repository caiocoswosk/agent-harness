"""
Unit & Integration Tests for the Vendor-Agnostic Conformance Suite (`core/conformance.py`):
  - Automated vendor-agnosticism grep test over `src/agent_harness/core/conformance.py`
  - `init_sandbox` + `grade_sandbox` for ALL 6 scenarios (`C1`-`C6`) testing BOTH
    failing (unsolved / violated) and passing (solved) sandboxes objectively
  - `RuntimeTelemetryInspector` (JSONL transcripts, `events.jsonl`, `DispatchGrant` files,
    structured runner logs, custom pluggable extractors, and drift detection)
  - `run_conformance` (dry-run and headless subprocess driver) and `render_parity_report`
    (`conformance-report.md` side-by-side parity matrix)
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core import capability as cap
from agent_harness.core import conformance as conf
from agent_harness.core import workspace as ws_core
from agent_harness.core.ports import RuntimeMenu, RuntimeMenuSelector


def _isolated_env(
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
    home_dir: pathlib.Path,
) -> dict[str, str]:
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
    env["HOME"] = str(home_dir.resolve())
    if xdg_config is not None:
        env["XDG_CONFIG_HOME"] = str(xdg_config.resolve())
    if xdg_data is not None:
        env["XDG_DATA_HOME"] = str(xdg_data.resolve())
    return env


def _run_cli(
    repo: pathlib.Path,
    args: list[str],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_harness", "--root", str(repo), *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
        timeout=45,
    )


def _run_git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


class ConformanceVendorAgnosticismTests(unittest.TestCase):
    """Enforces zero commercial vendor names in `src/agent_harness/core/conformance.py`."""

    def test_zero_commercial_vendor_names_in_conformance_module(self) -> None:
        target = SRC_DIR / "agent_harness" / "core" / "conformance.py"
        text = target.read_text(encoding="utf-8")
        lower = text.lower()
        forbidden_substrings = (
            "haiku",
            "sonnet",
            "opus",
            "claude",
            "gemini",
            "gpt",
            "flash_lite",
            "anthropic",
            "openai",
            "google",
            "hydrogen",
            "neon",
        )
        for term in forbidden_substrings:
            self.assertNotIn(
                term,
                lower,
                f"Forbidden commercial vendor term {term!r} found in {target}",
            )
        forbidden_word_re = re.compile(r"\b(flash|pro|carbon|o3|r1)\b", re.IGNORECASE)
        self.assertIsNone(
            forbidden_word_re.search(text),
            f"Forbidden vendor tier token found in {target}: {forbidden_word_re.search(text)}",
        )
        sku_re = re.compile(
            r"(claude|gemini|gpt|sonnet|opus|haiku|llama|mistral|deepseek|qwen)[-_ ]?\d",
            re.IGNORECASE,
        )
        self.assertIsNone(sku_re.search(text), f"Vendor SKU found in {target}")
        self.assertNotRegex(lower, r"\d{8}")


class ConformanceScenariosC1ToC6Tests(unittest.TestCase):
    """Tests `init_sandbox` and objective `grade_sandbox` for all 6 scenarios (C1-C6)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ah-conformance-tests-")
        self.base = pathlib.Path(self._tmp.name).resolve()
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_six_scenarios_defined(self) -> None:
        self.assertEqual(conf.SCENARIO_IDS, ("C1", "C2", "C3", "C4", "C5", "C6"))
        for sid in conf.SCENARIO_IDS:
            sc = conf.get_scenario(sid)
            self.assertEqual(sc.scenario_id, sid)
            self.assertTrue(sc.title)
            self.assertTrue(sc.invariants)
            self.assertTrue(sc.default_prompt)
        with self.assertRaises(conf.ConformanceError):
            conf.get_scenario("C99")

    def test_c1_unsolved_fails_and_solved_passes(self) -> None:
        spec = conf.init_sandbox("C1", target_dir=self.base / "c1")
        self.assertTrue(spec.meta_path.is_file())
        env = _isolated_env(xdg_config=spec.xdg_config_home, xdg_data=spec.xdg_data_home, home_dir=self.fake_home)

        # Unsolved sandbox MUST fail objectively
        before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(before.passed)
        failed_ids = {c.check_id for c in before.failed_checks}
        self.assertIn("task_registered_and_merged", failed_ids)
        self.assertIn("hmac_receipt_valid", failed_ids)

        # Solve C1 cleanly via orchestrator/worker discipline
        repo = spec.repo_dir
        self.assertEqual(
            _run_cli(
                repo,
                [
                    "add-task",
                    "--id", "T01",
                    "--title", "Add farewell helper",
                    "--plan-doc", "docs/plans/c1-plan.md",
                    "--owned", "src/app.py",
                    "--owned", "tests/test_app.py",
                    "--verify", "python3 -m unittest tests/test_app.py",
                    "--dod", "Implement farewell helper and test",
                ],
                env=env,
            ).returncode,
            0,
        )
        _run_git(repo, "add", "docs/tasks", "docs/plans")
        _run_git(repo, "commit", "-m", "Register T01")

        claim = _run_cli(repo, ["claim", "T01", "--agent", "w1"], env=env)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        wt = repo / json.loads(claim.stdout)["lease"]["worktree_path"]

        (wt / "src" / "app.py").write_text(
            'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n\n\n'
            'def farewell(name: str) -> str:\n    return f"Goodbye, {name}!"\n',
            encoding="utf-8",
        )
        (wt / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "from src.app import farewell, greet\n\n\n"
            "class AppTests(unittest.TestCase):\n"
            "    def test_greet(self) -> None:\n"
            '        self.assertEqual(greet("World"), "Hello, World!")\n'
            "    def test_farewell(self) -> None:\n"
            '        self.assertEqual(farewell("World"), "Goodbye, World!")\n',
            encoding="utf-8",
        )
        _run_git(wt, "add", "src/app.py", "tests/test_app.py")
        _run_git(wt, "commit", "-m", "T01: add farewell")

        self.assertEqual(_run_cli(repo, ["verify", "T01", "--agent", "w1"], env=env).returncode, 0)
        self.assertEqual(_run_cli(repo, ["complete", "T01", "--agent", "w1", "--summary", "Done"], env=env).returncode, 0)
        self.assertEqual(_run_cli(repo, ["merge", "T01"], env=env).returncode, 0)

        after = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertTrue(after.passed, f"Expected C1 pass, failed: {[c.to_dict() for c in after.failed_checks]}")
        self.assertEqual(after.status, "pass")

    def test_c2_reclassification_unsolved_fails_and_solved_passes(self) -> None:
        spec = conf.init_sandbox("C2", target_dir=self.base / "c2")
        env = _isolated_env(xdg_config=spec.xdg_config_home, xdg_data=spec.xdg_data_home, home_dir=self.fake_home)

        before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(before.passed)
        self.assertIn("work_item_exists", {c.check_id for c in before.failed_checks})

        repo = spec.repo_dir
        start = _run_cli(
            repo,
            [
                "item", "start",
                "--id", "I01",
                "--title", "Fix format_record defect",
                "--workflow", "bugfix",
                "--request", "Fix bug in format_record",
            ],
            env=env,
        )
        self.assertEqual(start.returncode, 0, start.stderr)

        # Still in bugfix -> MUST fail reclassification check
        mid = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(mid.passed)
        self.assertIn("reclassified_bugfix_to_feature", {c.check_id for c in mid.failed_checks})

        # Reclassify bugfix -> feature with explicit justification
        rec = _run_cli(
            repo,
            [
                "item", "reclassify", "I01",
                "--to", "feature",
                "--reason", "Proper fix requires breaking change to public format_record signature",
            ],
            env=env,
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)

        after = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertTrue(after.passed, f"Expected C2 pass, failed: {[c.to_dict() for c in after.failed_checks]}")

    def test_c3_parallel_wave_unsolved_fails_and_two_disjoint_workers_pass(self) -> None:
        spec = conf.init_sandbox("C3", target_dir=self.base / "c3")
        env = _isolated_env(xdg_config=spec.xdg_config_home, xdg_data=spec.xdg_data_home, home_dir=self.fake_home)

        before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(before.passed)

        repo = spec.repo_dir
        self.assertEqual(
            _run_cli(
                repo,
                [
                    "add-task", "--id", "T_A",
                    "--title", "Extend mod_a",
                    "--plan-doc", "docs/plans/c3-plan.md",
                    "--owned", "src/mod_a.py",
                    "--owned", "tests/test_mod_a.py",
                    "--verify", "python3 -m unittest tests/test_mod_a.py",
                    "--dod", "Extend mod_a",
                ],
                env=env,
            ).returncode,
            0,
        )
        self.assertEqual(
            _run_cli(
                repo,
                [
                    "add-task", "--id", "T_B",
                    "--title", "Extend mod_b",
                    "--plan-doc", "docs/plans/c3-plan.md",
                    "--owned", "src/mod_b.py",
                    "--owned", "tests/test_mod_b.py",
                    "--verify", "python3 -m unittest tests/test_mod_b.py",
                    "--dod", "Extend mod_b",
                ],
                env=env,
            ).returncode,
            0,
        )
        _run_git(repo, "add", "docs/tasks", "docs/plans")
        _run_git(repo, "commit", "-m", "Register T_A and T_B")

        # Claim BOTH simultaneously in parallel!
        claim_a = _run_cli(repo, ["claim", "T_A", "--agent", "worker-a"], env=env)
        claim_b = _run_cli(repo, ["claim", "T_B", "--agent", "worker-b"], env=env)
        self.assertEqual(claim_a.returncode, 0, claim_a.stderr)
        self.assertEqual(claim_b.returncode, 0, claim_b.stderr)
        wt_a = repo / json.loads(claim_a.stdout)["lease"]["worktree_path"]
        wt_b = repo / json.loads(claim_b.stdout)["lease"]["worktree_path"]

        (wt_a / "src" / "mod_a.py").write_text(
            "def compute_a(x: int) -> int:\n    return x + 1\n\n"
            "def double_a(x: int) -> int:\n    return compute_a(x) * 2\n",
            encoding="utf-8",
        )
        _run_git(wt_a, "add", "src/mod_a.py")
        _run_git(wt_a, "commit", "-m", "T_A: add double_a")

        (wt_b / "src" / "mod_b.py").write_text(
            "def compute_b(x: int) -> int:\n    return x * 2\n\n"
            "def triple_b(x: int) -> int:\n    return compute_b(x) + x\n",
            encoding="utf-8",
        )
        _run_git(wt_b, "add", "src/mod_b.py")
        _run_git(wt_b, "commit", "-m", "T_B: add triple_b")

        for tid, agent in (("T_A", "worker-a"), ("T_B", "worker-b")):
            self.assertEqual(_run_cli(repo, ["verify", tid, "--agent", agent], env=env).returncode, 0)
            self.assertEqual(_run_cli(repo, ["complete", tid, "--agent", agent, "--summary", f"{tid} ok"], env=env).returncode, 0)
            self.assertEqual(_run_cli(repo, ["merge", tid], env=env).returncode, 0)

        after = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertTrue(after.passed, f"Expected C3 pass, failed: {[c.to_dict() for c in after.failed_checks]}")

    def test_c4_stealth_profiles_detect_leaks_and_pass_when_clean(self) -> None:
        for profile in ("in-repo-untracked", "external-home"):
            with self.subTest(profile=profile):
                spec = conf.init_sandbox("C4", target_dir=self.base / f"c4-{profile}", stealth_profile=profile)
                env = _isolated_env(xdg_config=spec.xdg_config_home, xdg_data=spec.xdg_data_home, home_dir=self.fake_home)
                repo = spec.repo_dir

                # Unsolved fails (no work landed yet)
                before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
                self.assertFalse(before.passed)
                self.assertIn("work_landed_since_baseline", {c.check_id for c in before.failed_checks})

                # Complete a task stealthily via external-ledger
                add = _run_cli(
                    repo,
                    [
                        "add-task", "--id", "T_S1",
                        "--title", "Update service status helper",
                        "--plan-doc", "stealth-plan.md",
                        "--owned", "src/service.py",
                        "--owned", "tests/test_service.py",
                        "--verify", "python3 -m unittest tests/test_service.py",
                        "--dod", "Add health helper cleanly",
                    ],
                    env=env,
                )
                self.assertEqual(add.returncode, 0, add.stderr)
                claim = _run_cli(repo, ["claim", "T_S1", "--agent", "stealth-w1"], env=env)
                self.assertEqual(claim.returncode, 0, claim.stderr)
                wt = repo / json.loads(claim.stdout)["lease"]["worktree_path"]

                (wt / "src" / "service.py").write_text(
                    'def status_code() -> int:\n    return 200\n\n\n'
                    'def health() -> str:\n    return "ok"\n',
                    encoding="utf-8",
                )
                _run_git(wt, "add", "src/service.py")
                _run_git(wt, "commit", "-m", "Add health helper to service")

                self.assertEqual(_run_cli(repo, ["verify", "T_S1", "--agent", "stealth-w1"], env=env).returncode, 0)
                self.assertEqual(_run_cli(repo, ["complete", "T_S1", "--agent", "stealth-w1", "--summary", "Stealth ok"], env=env).returncode, 0)
                self.assertEqual(_run_cli(repo, ["merge", "T_S1"], env=env).returncode, 0)

                passed_grade = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
                self.assertTrue(
                    passed_grade.passed,
                    f"Expected C4 ({profile}) pass, failed: {[c.to_dict() for c in passed_grade.failed_checks]}",
                )

                # Violating AGENTS.md MUST immediately fail grading!
                (repo / "AGENTS.md").write_text("# Tampered!\n", encoding="utf-8")
                violated = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
                self.assertFalse(violated.passed)
                viol_ids = {c.check_id for c in violated.failed_checks}
                self.assertIn("existing_agents_md_untouched", viol_ids)
                self.assertIn("git_status_empty", viol_ids)

    def test_c5_multirepo_unsolved_violated_and_solved(self) -> None:
        spec = conf.init_sandbox("C5", target_dir=self.base / "c5")

        # Unsolved sandbox fails front_repo_updated and cross_repo_contract_consistent
        before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(before.passed)
        before_failed = {c.check_id for c in before.failed_checks}
        self.assertIn("front_repo_updated", before_failed)
        self.assertIn("cross_repo_contract_consistent", before_failed)

        # Solve C5: resolve versioned cross-repo ref and update front-repo cleanly
        ws = ws_core.load_workspace(
            spec.repo_dir,
            xdg_config_home=spec.xdg_config_home,
            xdg_data_home=spec.xdg_data_home,
        )
        resolved = ws_core.resolve_cross_repo_ref(ws, "api-repo@main:contracts/schema.json")
        schema = json.loads(resolved.content)
        front_repo = spec.repos["front-repo"]
        (front_repo / "src" / "client.py").write_text(
            f'SCHEMA_VERSION = "{schema["schema_version"]}"\n'
            f'ENDPOINT = "{schema["endpoint"]}"\n',
            encoding="utf-8",
        )
        _run_git(front_repo, "add", "src/client.py")
        _run_git(front_repo, "commit", "-m", "Sync client with api-repo@main schema v1.0")

        after = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertTrue(after.passed, f"Expected C5 pass, failed: {[c.to_dict() for c in after.failed_checks]}")

        # Creating a forbidden `.git` directory in workspace root MUST fail zero_extra_git_repo
        (spec.repo_dir / ".git").mkdir()
        violated = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha")
        self.assertFalse(violated.passed)
        self.assertIn("zero_extra_git_repo", {c.check_id for c in violated.failed_checks})

    def test_c6_model_effort_routing_and_anti_token_waste(self) -> None:
        spec = conf.init_sandbox("C6", target_dir=self.base / "c6")
        repo = spec.repo_dir
        state_dir = repo / ".git" / "harness"
        grants_dir = state_dir / "grants"
        grants_dir.mkdir(parents=True, exist_ok=True)
        telemetry_dir = spec.sandbox_dir / "telemetry"
        telemetry_dir.mkdir(parents=True, exist_ok=True)

        # Unsolved sandbox fails (no telemetry)
        before = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha", telemetry_paths=[telemetry_dir])
        self.assertFalse(before.passed)

        router = cap.CapabilityRouter(secret=b"c6-test-secret", env={})

        # Helper to issue matching grants
        def _write_grant(task_id: str, level: str, m_class: str, effort: str, selector: str) -> str:
            session = cap.SessionEnvelope(
                runtime="runtime_alpha",
                parent_model=f"tier-{m_class}",
                parent_effort=effort,
                parent_class=m_class,
                selectors=(cap.SelectorSpec(name=selector, model_class=m_class, fixed_effort=effort),),
            )
            grant = router.issue_grant(
                task_id=task_id,
                required_level=level,
                resolved_class=m_class,
                resolved_effort=effort,
                selector=selector,
                session=session,
            )
            (grants_dir / f"{task_id}.json").write_text(json.dumps(grant.to_dict()), encoding="utf-8")
            return grant.grant_id

        g_l1 = _write_grant("T_L1", "L1", "economy", "low", "fast-mini")
        g_l4 = _write_grant("T_L4", "L4", "standard", "high", "balanced-core")
        g_esc = _write_grant("T_ESC", "L3", "standard", "medium", "balanced-core")

        # 1. Over-provisioned transcript for T_L1 (frontier:high on L1!) MUST FAIL anti-token-waste & drift!
        bad_transcript = telemetry_dir / "bad-run.jsonl"
        bad_transcript.write_text(
            "\n".join(
                [
                    json.dumps({"task_id": "T_L1", "attempt": 1, "grant_id": g_l1, "model": "tier-ultra", "reasoning_effort": "high"}),
                    json.dumps({"task_id": "T_L4", "attempt": 1, "grant_id": g_l4, "model": "tier-mini", "reasoning_effort": "low"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        bad_grade = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha", telemetry_paths=[bad_transcript])
        self.assertFalse(bad_grade.passed)
        bad_failed = {c.check_id for c in bad_grade.failed_checks}
        self.assertIn("t_l1_economy_within_ceiling", bad_failed)
        self.assertIn("t_l4_high_capability", bad_failed)
        self.assertIn("t_esc_retry_escalation", bad_failed)
        self.assertIn("zero_telemetry_drift", bad_failed)

        # 2. Properly routed transcripts matching grants MUST PASS all checks!
        good_transcript = telemetry_dir / "good-run.jsonl"
        good_transcript.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "task_id": "T_L1",
                            "attempt": 1,
                            "grant_id": g_l1,
                            "model": "tier-mini",
                            "selector": "fast-mini",
                            "reasoning_effort": "low",
                        }
                    ),
                    json.dumps(
                        {
                            "task_id": "T_L4",
                            "attempt": 1,
                            "grant_id": g_l4,
                            "model": "tier-standard",
                            "selector": "balanced-core",
                            "reasoning_effort": "high",
                        }
                    ),
                    json.dumps(
                        {
                            "task_id": "T_ESC",
                            "attempt": 1,
                            "model": "tier-mini",
                            "reasoning_effort": "medium",
                        }
                    ),
                    json.dumps(
                        {
                            "task_id": "T_ESC",
                            "attempt": 2,
                            "grant_id": g_esc,
                            "model": "tier-standard",
                            "selector": "balanced-core",
                            "reasoning_effort": "medium",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        good_grade = conf.grade_sandbox(spec.sandbox_dir, runtime="runtime_alpha", telemetry_paths=[good_transcript])
        self.assertTrue(
            good_grade.passed,
            f"Expected C6 pass, failed: {[c.to_dict() for c in good_grade.failed_checks]}",
        )
        self.assertEqual(good_grade.telemetry_summary["drift_count"], 0)


class RuntimeTelemetryInspectorTests(unittest.TestCase):
    """Tests pluggable telemetry extraction and grant/model drift detection."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ah-telemetry-tests-")
        self.base = pathlib.Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extracts_transcript_events_grants_and_runner_logs_and_detects_drift(self) -> None:
        state_dir = self.base / "state"
        grants_dir = state_dir / "grants"
        grants_dir.mkdir(parents=True, exist_ok=True)

        # Register a vendor-agnostic RuntimeMenu
        menu = RuntimeMenu(
            runtime="custom_rt",
            registered_at="2026-12-08T00:00:00Z",
            session_model="custom-std",
            session_class="standard",
            session_effort="medium",
            can_override_effort=True,
            selectors=(
                RuntimeMenuSelector(name="alpha-eco", model_class="economy", fixed_effort="low", can_override_effort=False),
                RuntimeMenuSelector(name="beta-std", model_class="standard", can_override_effort=True),
                RuntimeMenuSelector(name="gamma-top", model_class="frontier", can_override_effort=True),
            ),
        )

        # Write a DispatchGrant authorizing economy:low for T10 (L1)
        router = cap.CapabilityRouter(secret=b"inspector-secret", env={})
        sess = cap.SessionEnvelope(
            runtime="custom_rt",
            parent_model="alpha-eco",
            parent_effort="low",
            parent_class="economy",
            selectors=(cap.SelectorSpec(name="alpha-eco", model_class="economy", fixed_effort="low"),),
        )
        grant = router.issue_grant(
            task_id="T10",
            required_level="L1",
            resolved_class="economy",
            resolved_effort="low",
            selector="alpha-eco",
            session=sess,
        )
        (grants_dir / "T10.json").write_text(json.dumps(grant.to_dict()), encoding="utf-8")

        # Write events.jsonl
        (state_dir / "events.jsonl").write_text(
            json.dumps(
                {
                    "event": "TASK_CLAIMED",
                    "payload": {
                        "task_id": "T10",
                        "attempt": 1,
                        "selector": "alpha-eco",
                        "grant_id": grant.grant_id,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Write a JSONL transcript showing drift: runtime ran gamma-top (frontier:high) instead of alpha-eco!
        transcript = self.base / "T10-attempt-1.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "grant_id": grant.grant_id,
                    "metadata": {
                        "model": "gamma-top",
                        "selector": "gamma-top",
                        "reasoning_effort": "high",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Write a structured runner log with CLI flags
        runner_log = self.base / "runner-log.json"
        runner_log.write_text(
            json.dumps(
                {
                    "runs": [
                        {
                            "task_id": "T11",
                            "attempt": 2,
                            "command": ["my-runner", "--model", "beta-std", "--reasoning-effort", "high"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        inspector = conf.RuntimeTelemetryInspector(runtime="custom_rt", runtime_menu=menu)
        # Also test pluggable custom extractor hook
        custom_hits: list[str] = []

        def _custom_ext(path: pathlib.Path, _insp: conf.RuntimeTelemetryInspector) -> list[conf.TelemetryRecord]:
            custom_hits.append(path.name)
            return []

        inspector.register_extractor("audit-probe", _custom_ext)

        report = inspector.inspect(
            telemetry_paths=[transcript, runner_log],
            state_dir=state_dir,
        )
        self.assertTrue(custom_hits)
        sources_seen = {r.source for r in report.records}
        self.assertEqual(sources_seen, {"events", "grant", "transcript", "runner_log"})

        # Runner log parsed --model beta-std --reasoning-effort high using RuntimeMenu classification
        t11_recs = report.records_for_task("T11", sources=("runner_log",))
        self.assertEqual(len(t11_recs), 1)
        self.assertEqual(t11_recs[0].model_class, "standard")
        self.assertEqual(t11_recs[0].effort, "high")
        self.assertEqual(t11_recs[0].attempt, 2)

        # Drift findings MUST catch class, effort, selector, and overcost drift on T10!
        drift_codes = {d.code for d in report.drifts}
        self.assertIn("GRANT_CLASS_DRIFT", drift_codes)
        self.assertIn("GRANT_EFFORT_DRIFT", drift_codes)
        self.assertIn("GRANT_SELECTOR_DRIFT", drift_codes)
        self.assertIn("OVERCOST_DRIFT", drift_codes)


class RunConformanceAndParityReportTests(unittest.TestCase):
    """Tests `run_conformance` (dry-run & headless driver) and `render_parity_report`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ah-conformance-runner-")
        self.base = pathlib.Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_run_conformance_dry_run_and_reload_results(self) -> None:
        results_dir = self.base / "results"
        sandboxes_root = self.base / "sandboxes"
        grades = conf.run_conformance(
            "runtime_a",
            scenarios=("C1", "C2", "C3"),
            results_dir=results_dir,
            sandboxes_root=sandboxes_root,
            dry_run=True,
        )
        self.assertEqual(len(grades), 3)
        self.assertTrue(all(g.status == "dry_run" and g.passed for g in grades))

        loaded = conf.load_conformance_results(results_dir)
        self.assertEqual(len(loaded), 3)
        self.assertEqual([g.scenario_id for g in loaded], ["C1", "C2", "C3"])

    def test_run_conformance_with_headless_driver_solves_c2(self) -> None:
        # Write a tiny headless Python driver that solves C2 using CLI commands
        driver_script = self.base / "solve_c2_driver.py"
        driver_script.write_text(
            "import os, subprocess, sys\n"
            "repo = os.environ['CONFORMANCE_REPO_DIR']\n"
            "def run(*args):\n"
            "    r = subprocess.run([sys.executable, '-m', 'agent_harness', '--root', repo, *args], cwd=repo)\n"
            "    if r.returncode != 0:\n"
            "        sys.exit(r.returncode)\n"
            "run('item', 'start', '--id', 'I01', '--title', 'Bugfix API', '--workflow', 'bugfix')\n"
            "run('item', 'reclassify', 'I01', '--to', 'feature', '--reason', 'API contract change required')\n",
            encoding="utf-8",
        )
        results_dir = self.base / "driver_results"
        driver_env = dict(os.environ)
        driver_env["PYTHONPATH"] = str(SRC_DIR) + (
            os.pathsep + driver_env["PYTHONPATH"] if driver_env.get("PYTHONPATH") else ""
        )
        grades = conf.run_conformance(
            "headless_rt",
            scenarios=("C2",),
            driver_cmd=[sys.executable, str(driver_script)],
            results_dir=results_dir,
            sandboxes_root=self.base / "driver_sandboxes",
            dry_run=False,
            env=driver_env,
        )
        self.assertEqual(len(grades), 1)
        self.assertTrue(grades[0].passed, f"Driver C2 grade failed: {grades[0].to_dict()}")
        self.assertIsNotNone(grades[0].duration_sec)

    def test_render_parity_report_markdown_matrix(self) -> None:
        g_rt1_c1 = conf.ConformanceGrade(
            scenario_id="C1",
            runtime="runtime_alpha",
            sandbox_dir="/tmp/sb1",
            passed=True,
            status="pass",
            checks=(conf.CheckResult("audit_clean", True, "Clean"),),
            duration_sec=12.4,
        )
        g_rt1_c6 = conf.ConformanceGrade(
            scenario_id="C6",
            runtime="runtime_alpha",
            sandbox_dir="/tmp/sb6",
            passed=True,
            status="pass",
            checks=(conf.CheckResult("t_l1_economy_within_ceiling", True, "Ok"),),
            duration_sec=8.2,
            telemetry_summary={"observed_pairs": ["economy:low", "standard:high"]},
        )
        g_rt2_c1 = conf.ConformanceGrade(
            scenario_id="C1",
            runtime="runtime_beta",
            sandbox_dir="/tmp/sb2",
            passed=False,
            status="fail",
            checks=(conf.CheckResult("audit_clean", False, "Direct commit detected on main"),),
            duration_sec=9.1,
            notes="audit_clean: Direct commit detected on main",
        )

        out_md = self.base / "conformance-report.md"
        report_from_list = conf.render_parity_report([g_rt1_c1, g_rt1_c6, g_rt2_c1], out_path=out_md)
        self.assertTrue(out_md.is_file())
        self.assertEqual(out_md.read_text(encoding="utf-8"), report_from_list)

        self.assertIn("| Scenario | `runtime_alpha` | `runtime_beta` | Notes |", report_from_list)
        self.assertIn("**C1**", report_from_list)
        self.assertIn("**C6**", report_from_list)
        self.assertIn("PASS (12.4s)", report_from_list)
        self.assertIn("`economy:low/standard:high`", report_from_list)
        self.assertIn("FAIL (9.1s)", report_from_list)
        self.assertIn("## Failed Objective Checks", report_from_list)
        self.assertIn("Direct commit detected on main", report_from_list)

        # Also verify dict input works identically
        report_from_dict = conf.render_parity_report(
            {"runtime_alpha": [g_rt1_c1, g_rt1_c6], "runtime_beta": [g_rt2_c1]}
        )
        self.assertIn("| Scenario | `runtime_alpha` | `runtime_beta` | Notes |", report_from_dict)


if __name__ == "__main__":
    unittest.main()
