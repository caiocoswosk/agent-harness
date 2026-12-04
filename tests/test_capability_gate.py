#!/usr/bin/env python3
"""
Unit tests for T45: 2D Capability x Effort Router (L1-L5), strict `inherit` guard,
cost optimizer, mid-session drift gate, and 3-stage cognitive escalation.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
PKG_DIR = SRC_DIR / "agent_harness"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core.capability import (  # noqa: E402
    CODE_CAPABILITY_INSUFFICIENT,
    CODE_COST_CEILING_EXCEEDED,
    CODE_GRANT_EXPIRED,
    CODE_GRANT_INVALID_SIGNATURE,
    CODE_GRANT_LEVEL_MISMATCH,
    CODE_GRANT_TASK_MISMATCH,
    CODE_INHERIT_UNVERIFIED,
    CODE_OK,
    CODE_SESSION_DRIFT_DETECTED,
    DEFAULT_CONFIG_PATH,
    DEFAULT_RUNTIME_SELECTORS,
    EFFORT_LEVELS,
    EXIT_BLOCKED,
    EXIT_OK,
    MODEL_CLASSES,
    STATUS_BLOCKED_BY_CAPABILITY,
    STATUS_READY,
    CapabilityRouter,
    SelectorRecommendation,
    SelectorSpec,
    SessionEnvelope,
    build_session_envelope,
    default_selector_for_level,
    default_selectors_for_runtime,
    discover_transcript_path,
    escalated_level,
    introspect_transcript_model,
    load_capability_config,
    normalize_capability_level,
    parse_session_spec,
)
from agent_harness.core.ports import DispatchGrant, TaskSpec  # noqa: E402

EMPTY_ENV: dict[str, str] = {}
NOW = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)

# Expected (max_level, cost_weight) for every matrix cell with frontier top tier.
EXPECTED_MATRIX = {
    ("economy", "low"): ("L1", 1.0),
    ("economy", "medium"): ("L1", 1.5),
    ("economy", "high"): ("L2", 2.0),
    ("standard", "low"): ("L2", 3.0),
    ("standard", "medium"): ("L3", 5.0),
    ("standard", "high"): ("L4", 8.0),
    ("frontier", "low"): ("L3", 10.0),
    ("frontier", "medium"): ("L4", 15.0),
    ("frontier", "high"): ("L5", 25.0),
}


def _router() -> CapabilityRouter:
    cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
    return CapabilityRouter(cfg, secret="test-secret", env=EMPTY_ENV)


def _full_session(parent_model: str | None = "frontier", parent_effort: str | None = "high", **kw) -> SessionEnvelope:
    return SessionEnvelope(
        runtime="generic",
        parent_model=parent_model,
        parent_effort=parent_effort,
        selectors=(
            SelectorSpec(name="inherit"),
            SelectorSpec(name="economy"),
            SelectorSpec(name="standard"),
            SelectorSpec(name="frontier"),
        ),
        **kw,
    )


def _inherit_only(parent_model: str | None, parent_effort: str | None) -> SessionEnvelope:
    return SessionEnvelope(parent_model=parent_model, parent_effort=parent_effort)


class ConfigVendorNeutralityTests(unittest.TestCase):
    def test_no_versioned_vendor_skus(self) -> None:
        sku_re = re.compile(
            r"(claude|gemini|gpt|sonnet|opus|haiku|llama|mistral|deepseek|qwen)[-_ ]?\d",
            re.IGNORECASE,
        )
        for path in (DEFAULT_CONFIG_PATH, PKG_DIR / "core" / "capability.py"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(sku_re.search(text), f"vendor SKU found in {path}")
            self.assertNotRegex(text.lower(), r"\d{8}")  # dated snapshot ids

    def test_config_structure(self) -> None:
        raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(tuple(raw["classes"]), MODEL_CLASSES)
        self.assertEqual(tuple(raw["efforts"]), EFFORT_LEVELS)
        self.assertEqual(sorted(raw["levels"]), ["L1", "L2", "L3", "L4", "L5"])
        self.assertEqual(len(raw["matrix"]), 9)
        self.assertIn("local_override_schema", raw)
        self.assertNotIn("runtime_adapters", raw)


class MatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_all_matrix_cells(self) -> None:
        for (cls, eff), (lvl, cost) in EXPECTED_MATRIX.items():
            with self.subTest(cell=f"{cls}:{eff}"):
                self.assertEqual(self.router.cell_capability(cls, eff), (lvl, cost))

    def test_cost_monotonic_within_class(self) -> None:
        for cls in MODEL_CLASSES:
            costs = [self.router.cell_capability(cls, e)[1] for e in EFFORT_LEVELS]
            self.assertEqual(costs, sorted(costs))

    def test_standard_high_reaches_l5_when_top_tier_is_standard(self) -> None:
        self.assertEqual(self.router.cell_capability("standard", "high", top_tier_class="standard")[0], "L5")
        self.assertEqual(self.router.cell_capability("standard", "high", top_tier_class="frontier")[0], "L4")

    def test_every_level_dispatch_on_full_session(self) -> None:
        expected = {
            "L1": ("economy", "low"),
            "L2": ("economy", "high"),
            "L3": ("standard", "medium"),
            "L4": ("standard", "high"),
            "L5": ("frontier", "high"),
        }
        for lvl, pair in expected.items():
            with self.subTest(level=lvl):
                d = self.router.evaluate_dispatch(lvl, _full_session(), task_id="TX", now=NOW)
                self.assertTrue(d.allowed, d.reason)
                self.assertEqual((d.resolved_class, d.resolved_effort), pair)
                self.assertFalse(d.used_inherit)
                self.assertIsNotNone(d.grant)

    def test_every_inherit_cell_against_every_level(self) -> None:
        """Inherit-only sessions over all 9 cells x 5 levels give deterministic outcomes."""
        rank = {"L1": 1, "L2": 2, "L3": 3, "L4": 4, "L5": 5}
        ceilings = {"L1": 3.0, "L2": 5.0, "L3": 8.0, "L4": 25.0, "L5": 25.0}
        for (cls, eff), (max_lvl, cost) in EXPECTED_MATRIX.items():
            for lvl in rank:
                with self.subTest(cell=f"{cls}:{eff}", level=lvl):
                    d = self.router.evaluate_dispatch(lvl, _inherit_only(cls, eff), task_id="TX", now=NOW)
                    if rank[max_lvl] < rank[lvl]:
                        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)
                        self.assertFalse(d.allowed)
                    elif cost > ceilings[lvl]:
                        self.assertEqual(d.code, CODE_COST_CEILING_EXCEEDED)
                        self.assertFalse(d.allowed)
                    else:
                        self.assertEqual(d.code, CODE_OK)
                        self.assertTrue(d.used_inherit)


class CostOptimizerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_l4_prefers_standard_high_over_frontier_high(self) -> None:
        d = self.router.evaluate_dispatch("L4", _full_session(), task_id="T1", now=NOW)
        self.assertEqual(d.code, CODE_OK)
        self.assertEqual((d.resolved_class, d.resolved_effort), ("standard", "high"))
        self.assertEqual(d.selector, "standard")

    def test_l1_forces_economy_low(self) -> None:
        d = self.router.evaluate_dispatch("L1", _full_session(), task_id="T1", now=NOW)
        self.assertEqual((d.resolved_class, d.resolved_effort), ("economy", "low"))
        self.assertEqual(d.cost_weight, 1.0)

    def test_l1_without_economy_uses_low_effort(self) -> None:
        s = SessionEnvelope(
            parent_model="frontier", parent_effort="high",
            selectors=(SelectorSpec(name="inherit"), SelectorSpec(name="standard")),
        )
        d = self.router.evaluate_dispatch("L1", s, task_id="T1", now=NOW)
        self.assertEqual((d.resolved_class, d.resolved_effort), ("standard", "low"))
        self.assertFalse(d.used_inherit)

    def test_frontier_high_inherit_blocked_for_trivial_tasks(self) -> None:
        for lvl in ("L1", "L2", "L3"):
            with self.subTest(level=lvl):
                d = self.router.evaluate_dispatch(lvl, _inherit_only("frontier", "high"), task_id="T1", now=NOW)
                self.assertFalse(d.allowed)
                self.assertEqual(d.code, CODE_COST_CEILING_EXCEEDED)
                self.assertEqual(d.exit_code, EXIT_BLOCKED)
                self.assertEqual(d.status, STATUS_BLOCKED_BY_CAPABILITY)
                self.assertIsNone(d.grant)

    def test_allow_overcost_overrides_ceiling(self) -> None:
        d = self.router.evaluate_dispatch(
            "L1", _inherit_only("frontier", "high"), task_id="T1", allow_overcost=True, now=NOW
        )
        self.assertTrue(d.allowed)
        self.assertTrue(d.allow_overcost)
        self.assertTrue(d.grant.allow_overcost)
        self.assertTrue(d.used_inherit)

    def test_task_metadata_cost_ceiling_override(self) -> None:
        task = TaskSpec(id="T9", title="x", capability="L4", metadata={"cost_ceiling": 5.0})
        d = self.router.evaluate_dispatch(task, _inherit_only("standard", "high"), now=NOW)
        self.assertEqual(d.code, CODE_COST_CEILING_EXCEEDED)

    def test_legacy_alias_and_taskspec(self) -> None:
        self.assertEqual(normalize_capability_level("high"), "L4")
        self.assertEqual(normalize_capability_level("trivial"), "L1")
        with self.assertRaises(ValueError):
            normalize_capability_level("L9")
        task = TaskSpec(id="T7", title="x", capability="high")
        d = self.router.evaluate_dispatch(task, _full_session(), now=NOW)
        self.assertEqual(d.task_id, "T7")
        self.assertEqual(d.effective_level, "L4")


class UnderprovisioningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_weak_session_blocked_for_complex_task(self) -> None:
        s = SessionEnvelope(
            parent_model="economy", parent_effort="high",
            selectors=(SelectorSpec(name="inherit"), SelectorSpec(name="economy")),
        )
        d = self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertFalse(d.allowed)
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)
        self.assertEqual(d.exit_code, EXIT_BLOCKED)
        self.assertEqual(d.status, STATUS_BLOCKED_BY_CAPABILITY)

    def test_locked_effort_cannot_reach_l4(self) -> None:
        s = SessionEnvelope(
            parent_model="standard", parent_effort="medium",
            selectors=(SelectorSpec(name="inherit"), SelectorSpec(name="standard", fixed_effort="medium")),
        )
        d = self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)

    def test_runtime_cannot_override_effort_uses_parent_effort(self) -> None:
        s = SessionEnvelope(
            parent_model="standard", parent_effort="low", can_override_effort=False,
            selectors=(SelectorSpec(name="standard"),),
        )
        d = self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)

    def test_unverified_inherit_blocked(self) -> None:
        for model, effort in ((None, None), ("standard", None), (None, "high"), ("unknown", "high")):
            with self.subTest(model=model, effort=effort):
                d = self.router.evaluate_dispatch("L3", _inherit_only(model, effort), task_id="T1", now=NOW)
                self.assertFalse(d.allowed)
                self.assertEqual(d.code, CODE_INHERIT_UNVERIFIED)

    def test_inherit_never_assumed_l3(self) -> None:
        d = self.router.evaluate_dispatch("L1", SessionEnvelope(), task_id="T1", now=NOW)
        self.assertEqual(d.code, CODE_INHERIT_UNVERIFIED)

    def test_escalated_attempt_raises_required_level(self) -> None:
        self.assertEqual(escalated_level("L3", 1), "L3")
        self.assertEqual(escalated_level("L3", 2), "L4")
        self.assertEqual(escalated_level("L4", 5), "L5")
        d = self.router.evaluate_dispatch("L3", _inherit_only("standard", "medium"), task_id="T1", attempt=2, now=NOW)
        self.assertEqual(d.effective_level, "L4")
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)


class GrantAndDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()
        self.session = _full_session("standard", "high")
        self.decision = self.router.evaluate_dispatch("L4", self.session, task_id="T45", now=NOW)
        self.grant = self.decision.grant

    def test_grant_valid_on_unchanged_session(self) -> None:
        r = self.router.verify_grant(self.grant, self.session, task_id="T45", required_level="L4", now=NOW)
        self.assertTrue(r.valid)
        self.assertEqual(r.exit_code, EXIT_OK)

    def test_grant_roundtrip_dict(self) -> None:
        g2 = DispatchGrant.from_dict(json.loads(json.dumps(self.grant.to_dict())))
        self.assertTrue(self.router.verify_grant(g2, self.session, now=NOW).valid)

    def test_mid_session_model_switch_invalidates_grant(self) -> None:
        for drifted in (
            _full_session("economy", "high"),
            _full_session("standard", "low"),
            _full_session("other-model-name", "high"),
            _full_session("standard", "high", top_tier_class="standard"),
        ):
            r = self.router.verify_grant(self.grant, drifted, task_id="T45", now=NOW)
            self.assertFalse(r.valid)
            self.assertEqual(r.code, CODE_SESSION_DRIFT_DETECTED)
            self.assertEqual(r.exit_code, EXIT_BLOCKED)

    def test_drift_detection_under_one_ms(self) -> None:
        drifted = _full_session("economy", "low")
        n = 500
        start = time.perf_counter()
        for _ in range(n):
            r = self.router.verify_grant(self.grant, drifted, now=NOW)
        avg = (time.perf_counter() - start) / n
        self.assertFalse(r.valid)
        self.assertLess(avg, 0.001)

    def test_evaluate_under_one_ms(self) -> None:
        s = _full_session()
        n = 300
        start = time.perf_counter()
        for _ in range(n):
            self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertLess((time.perf_counter() - start) / n, 0.001)

    def test_grant_expires(self) -> None:
        later = NOW + dt.timedelta(seconds=self.router.config.max_grant_ttl_sec + 1)
        r = self.router.verify_grant(self.grant, self.session, now=later)
        self.assertEqual(r.code, CODE_GRANT_EXPIRED)

    def test_tampered_grant_rejected(self) -> None:
        d = self.grant.to_dict()
        d["resolved_class"] = "frontier"
        r = self.router.verify_grant(DispatchGrant.from_dict(d), self.session, now=NOW)
        self.assertEqual(r.code, CODE_GRANT_INVALID_SIGNATURE)
        other = CapabilityRouter(self.router.config, secret="other", env=EMPTY_ENV)
        self.assertEqual(other.verify_grant(self.grant, self.session, now=NOW).code, CODE_GRANT_INVALID_SIGNATURE)

    def test_task_and_level_mismatch(self) -> None:
        self.assertEqual(
            self.router.verify_grant(self.grant, self.session, task_id="T99", now=NOW).code,
            CODE_GRANT_TASK_MISMATCH,
        )
        self.assertEqual(
            self.router.verify_grant(self.grant, self.session, required_level="L5", now=NOW).code,
            CODE_GRANT_LEVEL_MISMATCH,
        )

    def test_ttl_is_bounded(self) -> None:
        g = self.router.issue_grant(
            task_id="T1", required_level="L1", resolved_class="economy", resolved_effort="low",
            selector="economy", session=self.session, ttl_sec=10**6, now=NOW,
        )
        span = dt.datetime.fromisoformat(g.expires_at.replace("Z", "+00:00")) - NOW
        self.assertLessEqual(span.total_seconds(), self.router.config.max_grant_ttl_sec)


class ClassifierAndSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_family_tokens(self) -> None:
        cases = {
            "acme-lite": "economy", "x-mini": "economy", "some-flash": "economy",
            "haiku": "economy", "hydrogen": "economy", "small-model": "economy",
            "opus": "frontier", "vendor-pro": "frontier", "ultra": "frontier",
            "carbon": "frontier", "o3": "frontier", "r1": "frontier",
            "sonnet": "standard", "neon": "standard", "mystery-model": "standard",
            "frontier": "frontier", "economy": "economy",
        }
        for model, cls in cases.items():
            with self.subTest(model=model):
                self.assertEqual(self.router.classify_model(model), cls)
        self.assertIsNone(self.router.classify_model(None))
        self.assertIsNone(self.router.classify_model("inherit"))
        self.assertIsNone(self.router.classify_model("unknown"))

    def test_env_model_overrides(self) -> None:
        env = {"HARNESS_MODEL_OVERRIDES": json.dumps({"mystery-model": "frontier"})}
        cfg = load_capability_config(local_path="/nonexistent/local.json", env=env)
        r = CapabilityRouter(cfg, secret="s", env=env)
        self.assertEqual(r.classify_model("mystery-model"), "frontier")

    def test_local_json_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp) / "local.json"
            local.write_text(json.dumps({"capability": {"model_overrides": {"acme-*": "economy"}}}), encoding="utf-8")
            cfg = load_capability_config(local_path=local, env=EMPTY_ENV)
            r = CapabilityRouter(cfg, secret="s", env=EMPTY_ENV)
            self.assertEqual(r.classify_model("acme-big"), "economy")

    def test_parse_session_spec(self) -> None:
        self.assertEqual(parse_session_spec("standard:high"), ("standard", "high"))
        self.assertEqual(parse_session_spec("provider:model:low"), ("provider:model", "low"))
        self.assertEqual(parse_session_spec(None), (None, None))
        self.assertEqual(parse_session_spec(None, default_effort="medium"), (None, "medium"))

    def test_build_session_envelope_from_env(self) -> None:
        cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
        s = build_session_envelope(env={"HARNESS_SESSION": "vendor-pro:high"}, config=cfg)
        self.assertEqual(s.parent_model, "vendor-pro")
        self.assertEqual(s.parent_effort, "high")
        self.assertEqual(self.router.resolve_parent_pair(s), ("frontier", "high"))

    def test_transcript_overrides_declared_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp) / "transcript.jsonl"
            tp.write_text(
                json.dumps({"model": "old-pro"}) + "\n" + json.dumps({"model": "new-flash"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(introspect_transcript_model(tp)[0], "new-flash")
            cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
            s = build_session_envelope(session_spec="vendor-pro:high", transcript_path=tp, config=cfg, env=EMPTY_ENV)
            self.assertEqual(s.parent_model, "new-flash")
            self.assertEqual(s.declared_model, "vendor-pro")
            self.assertEqual(s.session_source, "transcript")


class EscalationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_three_stages(self) -> None:
        modes = {1: "direct", 2: "diagnostic", 3: "surgical_containment", 7: "surgical_containment"}
        for attempt, mode in modes.items():
            with self.subTest(attempt=attempt):
                p = self.router.build_escalation_plan(attempt, "L3", error_sigs=("E1",), stderr_tail="boom", diff_summary="+x")
                self.assertEqual(p.mode, mode)
                if attempt == 1:
                    self.assertNotIn("boom", p.prompt_block)
                else:
                    self.assertIn("boom", p.prompt_block)
                    self.assertIn("E1", p.prompt_block)

    def test_single_model_runtime(self) -> None:
        p = self.router.build_escalation_plan(3, "L5", single_model_runtime=True)
        self.assertEqual(p.effective_level, "L5")
        self.assertIn("single-model", p.prompt_block)


class RuntimeSelectorProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
        self.router = CapabilityRouter(self.cfg, secret="test-secret", env=EMPTY_ENV)

    def test_default_runtime_selectors_are_versionless(self) -> None:
        version_re = re.compile(r"\d")
        for rt, specs in DEFAULT_RUNTIME_SELECTORS.items():
            self.assertTrue(specs, f"empty selector profile for {rt}")
            for sel in specs:
                self.assertIsNone(version_re.search(sel.name), f"version digit in {rt}:{sel.name}")
                if sel.model_hint:
                    self.assertIsNone(version_re.search(sel.model_hint))

    def test_build_session_envelope_claude_code_profile(self) -> None:
        for rt in ("claude_code", "claude-code"):
            with self.subTest(runtime=rt):
                s = build_session_envelope(runtime=rt, session_spec="sonnet:medium", config=self.cfg, env=EMPTY_ENV)
                by_name = {sel.name: sel for sel in s.selectors}
                self.assertEqual(set(by_name), {"haiku", "sonnet", "opus", "inherit"})
                self.assertEqual(by_name["haiku"].model_class, "economy")
                self.assertEqual(by_name["sonnet"].model_class, "standard")
                self.assertEqual(by_name["opus"].model_class, "frontier")
                self.assertTrue(by_name["inherit"].is_inherit)
                self.assertTrue(by_name["inherit"].can_override_effort)
                self.assertTrue(s.can_override_effort)

    def test_build_session_envelope_antigravity_profile(self) -> None:
        s = build_session_envelope(runtime="antigravity", session_spec="neon:medium", config=self.cfg, env=EMPTY_ENV)
        by_name = {sel.name: sel for sel in s.selectors}
        self.assertEqual(set(by_name), {"flash_lite", "flash", "pro", "inherit"})
        self.assertEqual((by_name["flash_lite"].model_class, by_name["flash_lite"].fixed_effort), ("economy", "low"))
        self.assertEqual((by_name["flash"].model_class, by_name["flash"].fixed_effort), ("economy", "high"))
        self.assertEqual((by_name["pro"].model_class, by_name["pro"].fixed_effort), ("standard", "high"))
        self.assertTrue(by_name["inherit"].is_inherit)
        for sel in s.selectors:
            self.assertFalse(sel.can_override_effort)
        self.assertFalse(s.can_override_effort)

    def test_build_session_envelope_generic_and_unknown_runtimes(self) -> None:
        for rt in ("opencode", "aider", "codex", "cursor", "goose", "generic", "custom_cli"):
            with self.subTest(runtime=rt):
                s = build_session_envelope(runtime=rt, config=self.cfg, env=EMPTY_ENV)
                self.assertEqual(len(s.selectors), 1)
                self.assertEqual(s.selectors[0].name, "inherit")
                self.assertTrue(s.selectors[0].is_inherit)
                self.assertEqual(default_selectors_for_runtime(rt), DEFAULT_RUNTIME_SELECTORS["generic"])

    def test_claude_code_versionless_routing_l1_to_l5(self) -> None:
        session = build_session_envelope(
            runtime="claude_code", session_spec="sonnet:medium", config=self.cfg, env=EMPTY_ENV
        )
        expected = {
            "L1": ("haiku", "economy", "low"),
            "L2": ("haiku", "economy", "high"),
            "L3": ("sonnet", "standard", "medium"),
            "L4": ("sonnet", "standard", "high"),
            "L5": ("opus", "frontier", "high"),
        }
        for lvl, (sel, cls, eff) in expected.items():
            with self.subTest(level=lvl):
                d = self.router.evaluate_dispatch(lvl, session, task_id=f"T-{lvl}", now=NOW)
                self.assertTrue(d.allowed, d.reason)
                self.assertEqual((d.selector, d.resolved_class, d.resolved_effort), (sel, cls, eff))

    def test_antigravity_versionless_routing_l1_to_l5(self) -> None:
        # Standard medium parent (e.g. neon:medium): L3 prefers cheaper inherit (cost 5.0 < pro 8.0), L5 blocked.
        std_session = build_session_envelope(
            runtime="antigravity", session_spec="neon:medium", config=self.cfg, env=EMPTY_ENV
        )
        expected_std = {
            "L1": ("flash_lite", "economy", "low", False),
            "L2": ("flash", "economy", "high", False),
            "L3": ("inherit", "standard", "medium", True),
            "L4": ("pro", "standard", "high", False),
        }
        for lvl, (sel, cls, eff, used_inh) in expected_std.items():
            with self.subTest(parent="neon:medium", level=lvl):
                d = self.router.evaluate_dispatch(lvl, std_session, task_id=f"T-{lvl}", now=NOW)
                self.assertTrue(d.allowed, d.reason)
                self.assertEqual((d.selector, d.resolved_class, d.resolved_effort, d.used_inherit), (sel, cls, eff, used_inh))

        l5_std = self.router.evaluate_dispatch("L5", std_session, task_id="T-L5", now=NOW)
        self.assertFalse(l5_std.allowed)
        self.assertEqual(l5_std.code, CODE_CAPABILITY_INSUFFICIENT)

        # Frontier high parent (e.g. carbon:high): L1-L4 use explicit cheap selectors; L5 uses inherit.
        frontier_session = build_session_envelope(
            runtime="antigravity", session_spec="carbon:high", config=self.cfg, env=EMPTY_ENV
        )
        expected_frontier = {
            "L1": ("flash_lite", "economy", "low", False),
            "L2": ("flash", "economy", "high", False),
            "L3": ("pro", "standard", "high", False),
            "L4": ("pro", "standard", "high", False),
            "L5": ("inherit", "frontier", "high", True),
        }
        for lvl, (sel, cls, eff, used_inh) in expected_frontier.items():
            with self.subTest(parent="carbon:high", level=lvl):
                d = self.router.evaluate_dispatch(lvl, frontier_session, task_id=f"T-{lvl}", now=NOW)
                self.assertTrue(d.allowed, d.reason)
                self.assertEqual((d.selector, d.resolved_class, d.resolved_effort, d.used_inherit), (sel, cls, eff, used_inh))

    def test_generic_runtime_routing_and_local_selector_overrides(self) -> None:
        # Default generic runtime (opencode): inherit-only, respects ceiling and floor.
        s_plain = build_session_envelope(
            runtime="opencode", session_spec="standard:medium", config=self.cfg, env=EMPTY_ENV
        )
        self.assertEqual(self.router.evaluate_dispatch("L3", s_plain, task_id="T1", now=NOW).selector, "inherit")
        self.assertEqual(
            self.router.evaluate_dispatch("L4", s_plain, task_id="T1", now=NOW).code,
            CODE_CAPABILITY_INSUFFICIENT,
        )
        self.assertEqual(
            self.router.evaluate_dispatch("L1", s_plain, task_id="T1", now=NOW).code,
            CODE_COST_CEILING_EXCEEDED,
        )

        # local.json selector_overrides can add concrete selectors for any generic runtime.
        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp) / "local.json"
            local.write_text(
                json.dumps(
                    {
                        "capability": {
                            "selector_overrides": {
                                "opencode": {
                                    "fast": {"model_class": "economy", "can_override_effort": True},
                                    "balanced": {"model_class": "standard", "can_override_effort": True},
                                    "deep": {"model_class": "frontier", "can_override_effort": True},
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg_override = load_capability_config(local_path=local, env=EMPTY_ENV)
            router_override = CapabilityRouter(cfg_override, secret="s", env=EMPTY_ENV)
            s_over = build_session_envelope(
                runtime="opencode", session_spec="standard:medium", config=cfg_override, env=EMPTY_ENV
            )
            self.assertEqual(router_override.evaluate_dispatch("L1", s_over, task_id="T1", now=NOW).selector, "fast")
            self.assertEqual(router_override.evaluate_dispatch("L4", s_over, task_id="T1", now=NOW).selector, "balanced")
            self.assertEqual(router_override.evaluate_dispatch("L5", s_over, task_id="T1", now=NOW).selector, "deep")
            self.assertEqual(default_selector_for_level("opencode", "L1", cfg_override), ("fast", "low"))
            self.assertEqual(default_selector_for_level("opencode", "L5", cfg_override), ("deep", "high"))

    def test_default_selector_for_level_across_runtimes(self) -> None:
        claude_expected = {
            "L1": ("haiku", "low"),
            "L2": ("haiku", "high"),
            "L3": ("sonnet", "medium"),
            "L4": ("sonnet", "high"),
            "L5": ("opus", "high"),
        }
        for lvl, exp in claude_expected.items():
            rec = default_selector_for_level("claude_code", lvl, self.cfg)
            self.assertIsInstance(rec, SelectorRecommendation)
            self.assertEqual(rec, exp)
            self.assertEqual((rec.selector, rec.effort), exp)

        agy_expected = {
            "L1": ("flash_lite", "low"),
            "L2": ("flash", "high"),
            "L3": ("pro", "high"),
            "L4": ("pro", "high"),
            "L5": ("inherit", "high"),
        }
        for lvl, exp in agy_expected.items():
            self.assertEqual(default_selector_for_level("antigravity", lvl, self.cfg), exp)

        for rt in ("generic", "opencode", "aider", "codex", "cursor", "goose"):
            for lvl, exp_eff in (("L1", "low"), ("L2", "high"), ("L3", "medium"), ("L4", "high"), ("L5", "high")):
                self.assertEqual(default_selector_for_level(rt, lvl, self.cfg), ("inherit", exp_eff))

        # Legacy aliases & attempt escalation
        self.assertEqual(default_selector_for_level("claude_code", "medium", self.cfg), ("sonnet", "medium"))
        self.assertEqual(default_selector_for_level("claude_code", "L3", self.cfg, attempt=2), ("sonnet", "high"))
        self.assertEqual(default_selector_for_level("claude_code", "L3", self.cfg, attempt=3), ("opus", "high"))

        # Top-tier standard allows pro on L5 for antigravity and sonnet on L5 for claude_code
        cfg_std_top = load_capability_config(
            local_path="/nonexistent/local.json", env={"HARNESS_TOP_TIER_CLASS": "standard"}
        )
        self.assertEqual(default_selector_for_level("antigravity", "L5", cfg_std_top), ("pro", "high"))
        self.assertEqual(default_selector_for_level("claude_code", "L5", cfg_std_top), ("sonnet", "high"))


class TranscriptAutoDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)

    def _write_transcript(self, path: pathlib.Path, model: str, effort: str | None = None) -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"model": model}
        if effort is not None:
            entry["reasoning_effort"] = effort
        path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
        return path

    def test_empty_env_returns_none(self) -> None:
        self.assertIsNone(discover_transcript_path(env=EMPTY_ENV))

    def test_discovers_via_harness_transcript_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = self._write_transcript(pathlib.Path(tmp) / "transcript.jsonl", "neon")
            found = discover_transcript_path(env={"HARNESS_TRANSCRIPT_PATH": str(tp)})
            self.assertEqual(found, tp)

    def test_discovers_via_conversation_id_and_app_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = pathlib.Path(tmp) / "antigravity-cli"
            conv_id = "conv-abc-123"
            tp = self._write_transcript(
                app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
                "carbon",
                "high",
            )
            env = {
                "ANTIGRAVITY_CONVERSATION_ID": conv_id,
                "ANTIGRAVITY_APP_DATA_DIR": str(app_data),
            }
            self.assertEqual(discover_transcript_path(runtime="antigravity", env=env), tp)

            s = build_session_envelope(
                runtime="antigravity", session_spec="neon:medium", config=self.cfg, env=env
            )
            self.assertEqual(s.parent_model, "carbon")
            self.assertEqual(s.parent_effort, "high")
            self.assertEqual(s.declared_model, "neon")
            self.assertEqual(s.session_source, "transcript")

            # Non-antigravity runtime does not leak ANTIGRAVITY_* conversation env vars.
            self.assertIsNone(discover_transcript_path(runtime="claude_code", env=env))

    def test_discovers_via_home_gemini_brain_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conv_id = "conv-home-456"
            tp = self._write_transcript(
                pathlib.Path(tmp)
                / ".gemini"
                / "antigravity-cli"
                / "brain"
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript.jsonl",
                "neon",
            )
            env = {"HOME": tmp, "ANTIGRAVITY_CONVERSATION_ID": conv_id}
            self.assertEqual(discover_transcript_path(runtime="antigravity", env=env), tp)

    def test_discovers_via_brain_dir_directly_and_with_conv_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_root = pathlib.Path(tmp) / "brain"
            conv_dir = brain_root / "conv-789"
            tp = self._write_transcript(
                conv_dir / ".system_generated" / "logs" / "transcript.jsonl",
                "hydrogen",
            )
            # Pointing directly at `<appDataDir>/brain/<id>`
            self.assertEqual(
                discover_transcript_path(env={"ANTIGRAVITY_BRAIN_DIR": str(conv_dir)}),
                tp,
            )
            # Pointing at `<appDataDir>/brain` + conversation ID
            self.assertEqual(
                discover_transcript_path(
                    env={"ANTIGRAVITY_BRAIN_DIR": str(brain_root), "ANTIGRAVITY_CONVERSATION_ID": "conv-789"}
                ),
                tp,
            )
            # Rejects unsafe path-traversal conversation IDs
            self.assertIsNone(
                discover_transcript_path(
                    env={"ANTIGRAVITY_BRAIN_DIR": str(brain_root), "ANTIGRAVITY_CONVERSATION_ID": "../conv-789"}
                )
            )


if __name__ == "__main__":
    unittest.main()
