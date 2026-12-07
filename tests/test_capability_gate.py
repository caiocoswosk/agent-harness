#!/usr/bin/env python3
"""
Unit tests for 100% vendor-agnostic 2D Capability x Effort Router (L1-L5),
Runtime Capability Handshake (`runtime-menu.json`), Budget Profiles (`budget` | `balanced` | `quality`),
Pluggable `SessionIntrospector` registry, Empirical Model Telemetry (`analyze_model_insights`),
strict `inherit` guard, mid-session drift gate, and 3-stage cognitive escalation.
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
    BUDGET_PROFILES,
    CAPABILITY_LEVELS,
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
    CapabilityConfigError,
    CapabilityRouter,
    DispatchDecision,
    SelectorRecommendation,
    SelectorSpec,
    SessionEnvelope,
    SessionIntrospectionResult,
    analyze_model_insights,
    build_session_envelope,
    default_selector_for_level,
    default_selectors_for_runtime,
    discover_transcript_path,
    escalated_level,
    introspect_session,
    introspect_transcript_model,
    list_introspectors,
    load_capability_config,
    load_runtime_menu,
    normalize_budget_profile,
    normalize_capability_level,
    parse_session_spec,
    register_introspector,
    register_runtime_menu,
    render_model_insights_text,
    reset_introspectors,
    runtime_menu_path,
    unregister_introspector,
)
from agent_harness.core.ports import (  # noqa: E402
    DispatchGrant,
    RuntimeMenu,
    RuntimeMenuSelector,
    TaskSpec,
)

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


def _router(*, budget_profile: str | None = None) -> CapabilityRouter:
    cfg = load_capability_config(
        local_path="/nonexistent/local.json",
        budget_profile=budget_profile,
        env=EMPTY_ENV,
    )
    return CapabilityRouter(cfg, secret="test-secret", env=EMPTY_ENV)


def _full_session(
    parent_model: str | None = "frontier",
    parent_effort: str | None = "high",
    **kw,
) -> SessionEnvelope:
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
    """Automated grep tests enforcing 100% vendor-agnostic core/capability.py & data/capabilities.json."""

    def test_zero_hardcoded_commercial_vendor_names(self) -> None:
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
        forbidden_word_re = re.compile(r"\b(flash|pro|carbon|o3|r1)\b", re.IGNORECASE)
        sku_re = re.compile(
            r"(claude|gemini|gpt|sonnet|opus|haiku|llama|mistral|deepseek|qwen)[-_ ]?\d",
            re.IGNORECASE,
        )
        targets = (DEFAULT_CONFIG_PATH, PKG_DIR / "core" / "capability.py")
        for path in targets:
            text = path.read_text(encoding="utf-8")
            lower = text.lower()
            for term in forbidden_substrings:
                self.assertNotIn(
                    term,
                    lower,
                    f"Forbidden commercial vendor term {term!r} found in {path}",
                )
            self.assertIsNone(
                forbidden_word_re.search(text),
                f"Forbidden vendor tier token found in {path}: {forbidden_word_re.search(text)}",
            )
            self.assertIsNone(sku_re.search(text), f"vendor SKU found in {path}")
            self.assertNotRegex(lower, r"\d{8}")  # dated snapshot ids

    def test_default_runtime_selectors_only_generic_inherit(self) -> None:
        self.assertEqual(set(DEFAULT_RUNTIME_SELECTORS.keys()), {"generic"})
        self.assertEqual(len(DEFAULT_RUNTIME_SELECTORS["generic"]), 1)
        self.assertEqual(DEFAULT_RUNTIME_SELECTORS["generic"][0].name, "inherit")
        self.assertTrue(DEFAULT_RUNTIME_SELECTORS["generic"][0].is_inherit)

    def test_config_structure(self) -> None:
        raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(tuple(raw["classes"]), MODEL_CLASSES)
        self.assertEqual(tuple(raw["efforts"]), EFFORT_LEVELS)
        self.assertEqual(tuple(CAPABILITY_LEVELS), ("L1", "L2", "L3", "L4", "L5"))
        self.assertEqual(sorted(raw["levels"]), ["L1", "L2", "L3", "L4", "L5"])
        self.assertEqual(len(raw["matrix"]), 9)
        self.assertEqual(set(raw["budget_profiles"].keys()), set(BUDGET_PROFILES))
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
                self.assertIsInstance(d, DispatchDecision)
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
            parent_model="frontier",
            parent_effort="high",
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


class BudgetProfileTests(unittest.TestCase):
    """Tests for vendor-agnostic budget profiles: budget | balanced | quality."""

    def test_normalize_budget_profile(self) -> None:
        self.assertEqual(normalize_budget_profile(None), "balanced")
        self.assertEqual(normalize_budget_profile("BUDGET"), "budget")
        self.assertEqual(normalize_budget_profile("quality"), "quality")
        with self.assertRaises(ValueError):
            normalize_budget_profile("turbo-max")

    def test_budget_profile_blocks_frontier_and_tightens_ceilings(self) -> None:
        router = _router(budget_profile="budget")
        session = _full_session()

        # L1-L4 route within tighter budget ceilings
        self.assertEqual(
            (
                router.evaluate_dispatch("L1", session, task_id="T1", now=NOW).resolved_class,
                router.evaluate_dispatch("L1", session, task_id="T1", now=NOW).resolved_effort,
            ),
            ("economy", "low"),
        )
        self.assertEqual(
            router.evaluate_dispatch("L4", session, task_id="T4", now=NOW).resolved_class,
            "standard",
        )

        # L5 requires frontier:high -> blocked under budget unless allow_overcost=True
        d_l5 = router.evaluate_dispatch("L5", session, task_id="T5", now=NOW)
        self.assertFalse(d_l5.allowed)
        self.assertEqual(d_l5.code, CODE_COST_CEILING_EXCEEDED)
        self.assertEqual(d_l5.budget_profile, "budget")

        # allow_overcost=True overrides budget restriction
        d_l5_over = router.evaluate_dispatch("L5", session, task_id="T5", allow_overcost=True, now=NOW)
        self.assertTrue(d_l5_over.allowed)
        self.assertTrue(d_l5_over.allow_overcost)
        self.assertEqual((d_l5_over.resolved_class, d_l5_over.resolved_effort), ("frontier", "high"))

        # Tighter L1 ceiling (2.0): standard:low (cost 3.0) allowed in balanced, blocked in budget
        std_low_only = _inherit_only("standard", "low")
        self.assertTrue(_router(budget_profile="balanced").evaluate_dispatch("L1", std_low_only, task_id="T1", now=NOW).allowed)
        d_budget_l1 = router.evaluate_dispatch("L1", std_low_only, task_id="T1", now=NOW)
        self.assertFalse(d_budget_l1.allowed)
        self.assertEqual(d_budget_l1.code, CODE_COST_CEILING_EXCEEDED)
        self.assertEqual(d_budget_l1.cost_ceiling, 2.0)

    def test_balanced_profile_default_2d_routing(self) -> None:
        router = _router(budget_profile="balanced")
        session = _full_session()
        expected = {
            "L1": ("economy", "low"),
            "L2": ("economy", "high"),
            "L3": ("standard", "medium"),
            "L4": ("standard", "high"),
            "L5": ("frontier", "high"),
        }
        for lvl, exp_pair in expected.items():
            d = router.evaluate_dispatch(lvl, session, task_id=f"B-{lvl}", now=NOW)
            self.assertTrue(d.allowed)
            self.assertEqual(d.budget_profile, "balanced")
            self.assertEqual((d.resolved_class, d.resolved_effort), exp_pair)

    def test_quality_profile_unlocks_standard_high_and_frontier_at_l3_l4(self) -> None:
        router = _router(budget_profile="quality")
        session = _full_session()

        d_l1 = router.evaluate_dispatch("L1", session, task_id="Q1", now=NOW)
        d_l3 = router.evaluate_dispatch("L3", session, task_id="Q3", now=NOW)
        d_l4 = router.evaluate_dispatch("L4", session, task_id="Q4", now=NOW)
        d_l5 = router.evaluate_dispatch("L5", session, task_id="Q5", now=NOW)

        self.assertEqual((d_l1.resolved_class, d_l1.resolved_effort), ("economy", "low"))
        self.assertEqual((d_l3.resolved_class, d_l3.resolved_effort), ("standard", "high"))
        self.assertEqual((d_l4.resolved_class, d_l4.resolved_effort), ("frontier", "medium"))
        self.assertEqual((d_l5.resolved_class, d_l5.resolved_effort), ("frontier", "high"))
        self.assertEqual(d_l4.budget_profile, "quality")

        # Under quality, frontier:medium (cost 15.0) is within L3 ceiling (15.0)
        frontier_med = _inherit_only("frontier", "medium")
        self.assertEqual(
            _router(budget_profile="balanced").evaluate_dispatch("L3", frontier_med, task_id="B3", now=NOW).code,
            CODE_COST_CEILING_EXCEEDED,
        )
        self.assertTrue(router.evaluate_dispatch("L3", frontier_med, task_id="Q3F", now=NOW).allowed)

        # Still falls back gracefully to standard:medium if that is the only selector available
        std_med_only = _inherit_only("standard", "medium")
        d_fallback = router.evaluate_dispatch("L3", std_med_only, task_id="Q3S", now=NOW)
        self.assertTrue(d_fallback.allowed)
        self.assertEqual((d_fallback.resolved_class, d_fallback.resolved_effort), ("standard", "medium"))

    def test_budget_profile_via_env_local_json_and_dispatch_override(self) -> None:
        cfg_env = load_capability_config(
            local_path="/nonexistent/local.json",
            env={"HARNESS_BUDGET_PROFILE": "quality"},
        )
        self.assertEqual(cfg_env.budget_profile, "quality")

        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp) / "local.json"
            local.write_text(json.dumps({"capability": {"budget_profile": "budget"}}), encoding="utf-8")
            cfg_local = load_capability_config(local_path=local, env=EMPTY_ENV)
            self.assertEqual(cfg_local.budget_profile, "budget")

            # Per-dispatch budget_profile kwarg overrides config default
            router = CapabilityRouter(cfg_local, secret="s", env=EMPTY_ENV)
            d = router.evaluate_dispatch("L4", _full_session(), task_id="T4", budget_profile="quality", now=NOW)
            self.assertTrue(d.allowed)
            self.assertEqual(d.budget_profile, "quality")
            self.assertEqual((d.resolved_class, d.resolved_effort), ("frontier", "medium"))


class RuntimeMenuHandshakeTests(unittest.TestCase):
    """Tests for Runtime Capability Handshake (`runtime-menu-<runtime>.json`) and 4-layer resolution."""

    def setUp(self) -> None:
        self.cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
        self.router = CapabilityRouter(self.cfg, secret="test-secret", env=EMPTY_ENV)

    def test_unregistered_runtime_falls_back_to_inherit_with_handshake_recommended(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for rt in ("runtime_a", "runtime_b", "future-agent-2029", "generic"):
                with self.subTest(runtime=rt):
                    s = build_session_envelope(
                        runtime=rt,
                        session_spec="standard:medium",
                        config=self.cfg,
                        state_dir=tmp,
                        env=EMPTY_ENV,
                    )
                    self.assertTrue(s.handshake_recommended)
                    self.assertEqual(len(s.selectors), 1)
                    self.assertEqual(s.selectors[0].name, "inherit")
                    self.assertTrue(s.selectors[0].is_inherit)
                    self.assertEqual(default_selectors_for_runtime(rt, state_dir=tmp), DEFAULT_RUNTIME_SELECTORS["generic"])
                    self.assertEqual(default_selector_for_level(rt, "L1", self.cfg, state_dir=tmp), ("inherit", "low"))
                    self.assertEqual(default_selector_for_level(rt, "L3", self.cfg, state_dir=tmp), ("inherit", "medium"))
                    self.assertEqual(default_selector_for_level(rt, "L5", self.cfg, state_dir=tmp), ("inherit", "high"))

                    d = self.router.evaluate_dispatch("L3", s, task_id="T1", now=NOW)
                    self.assertTrue(d.allowed)
                    self.assertTrue(d.handshake_recommended)
                    self.assertTrue(d.to_dict()["handshake_recommended"])

    def test_register_and_load_runtime_menu_effort_overridable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            menu = register_runtime_menu(
                tmp,
                "agent_alpha",
                {
                    "session_model": "alpha-mid",
                    "session_class": "standard",
                    "session_effort": "medium",
                    "can_override_effort": True,
                    "selectors": [
                        {"name": "tier-fast", "model_class": "economy", "can_override_effort": True},
                        {"name": "tier-mid", "model_class": "standard", "can_override_effort": True},
                        {"name": "tier-top", "model_class": "frontier", "can_override_effort": True},
                        {"name": "inherit", "is_inherit": True, "can_override_effort": True},
                    ],
                },
                now=NOW,
            )
            self.assertIsInstance(menu, RuntimeMenu)
            self.assertTrue(runtime_menu_path(tmp, "agent_alpha").is_file())
            loaded = load_runtime_menu(tmp, "agent_alpha")
            self.assertEqual(loaded, menu)
            self.assertIsNone(load_runtime_menu(tmp, "unregistered_runtime"))

            session = build_session_envelope(
                runtime="agent_alpha",
                config=self.cfg,
                state_dir=tmp,
                env=EMPTY_ENV,
            )
            self.assertFalse(session.handshake_recommended)
            self.assertEqual(session.parent_model, "alpha-mid")
            self.assertEqual(session.parent_class, "standard")
            self.assertEqual(session.parent_effort, "medium")
            self.assertEqual(session.session_source, "runtime_menu")
            self.assertTrue(session.can_override_effort)

            expected = {
                "L1": ("tier-fast", "economy", "low"),
                "L2": ("tier-fast", "economy", "high"),
                "L3": ("tier-mid", "standard", "medium"),
                "L4": ("tier-mid", "standard", "high"),
                "L5": ("tier-top", "frontier", "high"),
            }
            for lvl, (sel, cls, eff) in expected.items():
                with self.subTest(level=lvl):
                    d = self.router.evaluate_dispatch(lvl, session, task_id=f"T-{lvl}", now=NOW)
                    self.assertTrue(d.allowed, d.reason)
                    self.assertFalse(d.handshake_recommended)
                    self.assertEqual((d.selector, d.resolved_class, d.resolved_effort), (sel, cls, eff))

                    rec = default_selector_for_level("agent_alpha", lvl, self.cfg, state_dir=tmp)
                    self.assertIsInstance(rec, SelectorRecommendation)
                    self.assertEqual(rec, (sel, eff))

            # Escalated attempt routing using registered menu
            self.assertEqual(
                default_selector_for_level("agent_alpha", "L3", self.cfg, attempt=2, state_dir=tmp),
                ("tier-mid", "high"),
            )
            self.assertEqual(
                default_selector_for_level("agent_alpha", "L3", self.cfg, attempt=3, state_dir=tmp),
                ("tier-top", "high"),
            )

    def test_register_runtime_menu_fixed_effort_selectors(self) -> None:
        menu = RuntimeMenu(
            runtime="agent_beta",
            registered_at="2026-01-01T12:00:00Z",
            session_model="beta-core",
            session_class="standard",
            session_effort="medium",
            can_override_effort=False,
            selectors=(
                RuntimeMenuSelector(
                    name="beta-lite", model_class="economy", fixed_effort="low", can_override_effort=False
                ),
                RuntimeMenuSelector(
                    name="beta-fast", model_class="economy", fixed_effort="high", can_override_effort=False
                ),
                RuntimeMenuSelector(
                    name="beta-strong", model_class="standard", fixed_effort="high", can_override_effort=False
                ),
                RuntimeMenuSelector(name="inherit", is_inherit=True, can_override_effort=False),
            ),
        )

        # Standard medium parent: L3 prefers cheaper inherit (cost 5.0 < beta-strong 8.0), L5 blocked.
        std_session = build_session_envelope(
            runtime="agent_beta",
            runtime_menu=menu,
            config=self.cfg,
            env=EMPTY_ENV,
        )
        self.assertFalse(std_session.handshake_recommended)
        self.assertFalse(std_session.can_override_effort)
        expected_std = {
            "L1": ("beta-lite", "economy", "low", False),
            "L2": ("beta-fast", "economy", "high", False),
            "L3": ("inherit", "standard", "medium", True),
            "L4": ("beta-strong", "standard", "high", False),
        }
        for lvl, exp in expected_std.items():
            d = self.router.evaluate_dispatch(lvl, std_session, task_id=f"B-{lvl}", now=NOW)
            self.assertTrue(d.allowed, d.reason)
            self.assertEqual((d.selector, d.resolved_class, d.resolved_effort, d.used_inherit), exp)

        l5_std = self.router.evaluate_dispatch("L5", std_session, task_id="B-L5", now=NOW)
        self.assertFalse(l5_std.allowed)
        self.assertEqual(l5_std.code, CODE_CAPABILITY_INSUFFICIENT)

        # Frontier high parent with same menu: L1-L4 use cheap explicit selectors; L5 uses inherit.
        frontier_session = build_session_envelope(
            runtime="agent_beta",
            session_spec="frontier:high",
            runtime_menu=menu,
            config=self.cfg,
            env=EMPTY_ENV,
        )
        expected_frontier = {
            "L1": ("beta-lite", "economy", "low", False),
            "L2": ("beta-fast", "economy", "high", False),
            "L3": ("beta-strong", "standard", "high", False),
            "L4": ("beta-strong", "standard", "high", False),
            "L5": ("inherit", "frontier", "high", True),
        }
        for lvl, exp in expected_frontier.items():
            d = self.router.evaluate_dispatch(lvl, frontier_session, task_id=f"BF-{lvl}", now=NOW)
            self.assertTrue(d.allowed, d.reason)
            self.assertEqual((d.selector, d.resolved_class, d.resolved_effort, d.used_inherit), exp)

        # Top-tier standard allows beta-strong on L5
        cfg_std_top = load_capability_config(
            local_path="/nonexistent/local.json",
            env={"HARNESS_TOP_TIER_CLASS": "standard"},
        )
        self.assertEqual(
            default_selector_for_level("agent_beta", "L5", cfg_std_top, runtime_menu=menu),
            ("beta-strong", "high"),
        )

    def test_local_json_selector_overrides_layer(self) -> None:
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
            self.assertFalse(s_over.handshake_recommended)
            self.assertEqual(router_override.evaluate_dispatch("L1", s_over, task_id="T1", now=NOW).selector, "fast")
            self.assertEqual(router_override.evaluate_dispatch("L4", s_over, task_id="T1", now=NOW).selector, "balanced")
            self.assertEqual(router_override.evaluate_dispatch("L5", s_over, task_id="T1", now=NOW).selector, "deep")
            self.assertEqual(default_selector_for_level("opencode", "L1", cfg_override), ("fast", "low"))
            self.assertEqual(default_selector_for_level("opencode", "L5", cfg_override), ("deep", "high"))

    def test_malformed_runtime_menu_raises_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CapabilityConfigError):
                register_runtime_menu(
                    tmp,
                    "bad_rt",
                    {"selectors": [{"name": "x", "model_class": "invalid_tier"}]},
                )
            bad_path = runtime_menu_path(tmp, "corrupt_rt")
            bad_path.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(CapabilityConfigError):
                load_runtime_menu(tmp, "corrupt_rt")


class SessionIntrospectorTests(unittest.TestCase):
    """Tests for the pluggable `SessionIntrospector` registry."""

    def tearDown(self) -> None:
        reset_introspectors()

    def test_default_introspectors_registered(self) -> None:
        self.assertEqual(list_introspectors(), ("env", "transcript"))

    def test_custom_introspector_provides_live_model_and_selectors(self) -> None:
        class _CustomCliIntrospector:
            name = "custom_cli"

            def introspect(
                self,
                *,
                runtime: str = "generic",
                env=None,
                transcript_path=None,
                conversation_id=None,
                app_data_dir=None,
                brain_dir=None,
                prefer_transcript: bool = True,
            ) -> SessionIntrospectionResult | None:
                if runtime != "custom_cli":
                    return None
                return SessionIntrospectionResult(
                    parent_model="custom-core",
                    parent_effort="high",
                    parent_class="standard",
                    can_override_effort=True,
                    selectors=(
                        SelectorSpec(name="cli-mini", model_class="economy", can_override_effort=True),
                        SelectorSpec(name="cli-core", model_class="standard", can_override_effort=True),
                        SelectorSpec(name="cli-ultra", model_class="frontier", can_override_effort=True),
                        SelectorSpec(name="inherit", is_inherit=True, can_override_effort=True),
                    ),
                    source="custom_cli",
                )

        register_introspector(_CustomCliIntrospector(), priority=50)
        self.assertIn("custom_cli", list_introspectors())

        res = introspect_session(runtime="custom_cli", env=EMPTY_ENV)
        self.assertEqual(res.parent_model, "custom-core")
        self.assertEqual(res.parent_class, "standard")
        self.assertEqual(res.parent_effort, "high")
        self.assertEqual(len(res.selectors), 4)

        cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
        s = build_session_envelope(runtime="custom_cli", config=cfg, env=EMPTY_ENV)
        self.assertFalse(s.handshake_recommended)
        self.assertEqual(s.session_source, "custom_cli")
        router = CapabilityRouter(cfg, secret="s", env=EMPTY_ENV)
        self.assertEqual(router.evaluate_dispatch("L1", s, task_id="C1", now=NOW).selector, "cli-mini")
        self.assertEqual(router.evaluate_dispatch("L5", s, task_id="C5", now=NOW).selector, "cli-ultra")

        self.assertTrue(unregister_introspector("custom_cli"))
        self.assertFalse(unregister_introspector("custom_cli"))


class ModelInsightsTests(unittest.TestCase):
    """Tests for read-only empirical model telemetry (`analyze_model_insights`)."""

    def test_empty_or_missing_events_file(self) -> None:
        report = analyze_model_insights("/nonexistent/events.jsonl", min_samples=3)
        self.assertEqual(report["events_scanned"], 0)
        self.assertEqual(report["stats"], [])
        self.assertEqual(report["recommendations"], [])
        self.assertFalse(report["mutated"])
        self.assertIn("No selector outcome telemetry", render_model_insights_text(report))

    def test_detects_underperforming_selector_needing_escalation_without_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events_file = pathlib.Path(tmp) / "events.jsonl"
            lines = []
            # 3 tasks fail on `tier-mid` (standard) at L3, escalate to L4 (`tier-top`), and succeed there.
            for idx in range(1, 4):
                tid = f"T0{idx}"
                lines.append(
                    {
                        "event": "TASK_CLAIMED",
                        "payload": {
                            "task_id": tid,
                            "attempt": 1,
                            "selector": "tier-mid",
                            "resolved_class": "standard",
                            "capability": "L3",
                        },
                    }
                )
                lines.append(
                    {
                        "event": "VERIFY_FAILED",
                        "payload": {"task_id": tid, "attempt": 1},
                    }
                )
                lines.append(
                    {
                        "event": "TASK_ESCALATED",
                        "payload": {
                            "task_id": tid,
                            "attempt": 1,
                            "next_attempt": 2,
                            "next_capability": "L4",
                        },
                    }
                )
                lines.append(
                    {
                        "event": "TASK_CLAIMED",
                        "payload": {
                            "task_id": tid,
                            "attempt": 2,
                            "selector": "tier-top",
                            "resolved_class": "frontier",
                            "capability": "L4",
                        },
                    }
                )
                lines.append(
                    {
                        "event": "VERIFY_PASSED",
                        "payload": {"task_id": tid, "attempt": 2},
                    }
                )
                # Duplicate completion event for same (task_id, attempt) must NOT double-count!
                lines.append(
                    {
                        "event": "TASK_COMPLETED",
                        "payload": {"task_id": tid, "attempt": 2},
                    }
                )

            events_file.write_text(
                "\n".join(json.dumps(row) for row in lines) + "\n",
                encoding="utf-8",
            )
            before_bytes = DEFAULT_CONFIG_PATH.read_bytes()

            report = analyze_model_insights(events_file, min_samples=3)
            self.assertFalse(report["mutated"])
            self.assertEqual(DEFAULT_CONFIG_PATH.read_bytes(), before_bytes)

            by_key = {(s["model_or_selector"], s["capability_level"]): s for s in report["stats"]}
            mid_l3 = by_key[("tier-mid", "L3")]
            self.assertEqual(mid_l3["samples"], 3)
            self.assertEqual(mid_l3["failures"], 3)
            self.assertEqual(mid_l3["successes"], 0)
            self.assertEqual(mid_l3["escalations"], 3)
            self.assertEqual(mid_l3["succeeded_after_escalation"], 3)
            self.assertEqual(mid_l3["failure_rate"], 1.0)

            top_l4 = by_key[("tier-top", "L4")]
            self.assertEqual(top_l4["samples"], 3)
            self.assertEqual(top_l4["successes"], 3)
            self.assertEqual(top_l4["failures"], 0)

            self.assertEqual(len(report["recommendations"]), 1)
            rec = report["recommendations"][0]
            self.assertEqual(rec["kind"], "reclassify_downgrade")
            self.assertEqual(rec["selector"], "tier-mid")
            self.assertEqual(rec["capability_level"], "L3")
            self.assertEqual(rec["current_class"], "standard")
            self.assertEqual(rec["proposed_class"], "economy")
            self.assertEqual(rec["succeeded_after_escalation"], 3)
            self.assertFalse(rec["mutated"])

            rendered = render_model_insights_text(report)
            self.assertIn("tier-mid", rendered)
            self.assertIn("reclassify_downgrade", rendered)

            # Higher min_samples suppresses recommendations cleanly
            report_high_min = analyze_model_insights(events_file, min_samples=5)
            self.assertEqual(report_high_min["recommendations"], [])

    def test_proposes_upgrade_for_strong_economy_selector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events_file = pathlib.Path(tmp) / "events.jsonl"
            rows = []
            for idx in range(1, 5):
                rows.append(
                    {
                        "event": "TASK_COMPLETED",
                        "payload": {
                            "task_id": f"E{idx}",
                            "attempt": 1,
                            "selector": "fast-worker",
                            "model_class": "economy",
                            "capability": "L3",
                        },
                    }
                )
            events_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            report = analyze_model_insights(events_file, min_samples=3)
            self.assertEqual(len(report["recommendations"]), 1)
            rec = report["recommendations"][0]
            self.assertEqual(rec["kind"], "reclassify_upgrade")
            self.assertEqual(rec["proposed_class"], "standard")


class UnderprovisioningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_weak_session_blocked_for_complex_task(self) -> None:
        s = SessionEnvelope(
            parent_model="economy",
            parent_effort="high",
            selectors=(SelectorSpec(name="inherit"), SelectorSpec(name="economy")),
        )
        d = self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertFalse(d.allowed)
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)
        self.assertEqual(d.exit_code, EXIT_BLOCKED)
        self.assertEqual(d.status, STATUS_BLOCKED_BY_CAPABILITY)

    def test_locked_effort_cannot_reach_l4(self) -> None:
        s = SessionEnvelope(
            parent_model="standard",
            parent_effort="medium",
            selectors=(SelectorSpec(name="inherit"), SelectorSpec(name="standard", fixed_effort="medium")),
        )
        d = self.router.evaluate_dispatch("L4", s, task_id="T1", now=NOW)
        self.assertEqual(d.code, CODE_CAPABILITY_INSUFFICIENT)

    def test_runtime_cannot_override_effort_uses_parent_effort(self) -> None:
        s = SessionEnvelope(
            parent_model="standard",
            parent_effort="low",
            can_override_effort=False,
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
            task_id="T1",
            required_level="L1",
            resolved_class="economy",
            resolved_effort="low",
            selector="economy",
            session=self.session,
            ttl_sec=10**6,
            now=NOW,
        )
        span = dt.datetime.fromisoformat(g.expires_at.replace("Z", "+00:00")) - NOW
        self.assertLessEqual(span.total_seconds(), self.router.config.max_grant_ttl_sec)


class ClassifierAndSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_generic_structural_size_tier_tokens(self) -> None:
        cases = {
            "acme-lite": "economy",
            "x-mini": "economy",
            "small-model": "economy",
            "nano-coder": "economy",
            "tiny-fast": "economy",
            "micro-agent": "economy",
            "vendor-ultra": "frontier",
            "model-large": "frontier",
            "model-max": "frontier",
            "flagship-reasoning": "frontier",
            "heavy-thinker": "frontier",
            "core-model": "standard",
            "balanced-base": "standard",
            "mystery-model": "standard",
            "frontier": "frontier",
            "economy": "economy",
            "standard": "standard",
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
        s = build_session_envelope(env={"HARNESS_SESSION": "vendor-ultra:high"}, config=cfg)
        self.assertEqual(s.parent_model, "vendor-ultra")
        self.assertEqual(s.parent_effort, "high")
        self.assertEqual(self.router.resolve_parent_pair(s), ("frontier", "high"))

    def test_transcript_overrides_declared_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp) / "transcript.jsonl"
            tp.write_text(
                json.dumps({"model": "old-ultra"}) + "\n" + json.dumps({"model": "new-mini"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(introspect_transcript_model(tp)[0], "new-mini")
            cfg = load_capability_config(local_path="/nonexistent/local.json", env=EMPTY_ENV)
            s = build_session_envelope(session_spec="vendor-ultra:high", transcript_path=tp, config=cfg, env=EMPTY_ENV)
            self.assertEqual(s.parent_model, "new-mini")
            self.assertEqual(s.declared_model, "vendor-ultra")
            self.assertEqual(s.session_source, "transcript")


class EscalationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = _router()

    def test_three_stages(self) -> None:
        modes = {1: "direct", 2: "diagnostic", 3: "surgical_containment", 7: "surgical_containment"}
        for attempt, mode in modes.items():
            with self.subTest(attempt=attempt):
                p = self.router.build_escalation_plan(
                    attempt, "L3", error_sigs=("E1",), stderr_tail="boom", diff_summary="+x"
                )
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
            tp = self._write_transcript(pathlib.Path(tmp) / "transcript.jsonl", "core-model")
            found = discover_transcript_path(env={"HARNESS_TRANSCRIPT_PATH": str(tp)})
            self.assertEqual(found, tp)

    def test_discovers_via_conversation_id_and_app_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = pathlib.Path(tmp) / "runtime-data"
            conv_id = "conv-abc-123"
            tp = self._write_transcript(
                app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
                "flagship-model",
                "high",
            )
            env = {
                "HARNESS_CONVERSATION_ID": conv_id,
                "HARNESS_APP_DATA_DIR": str(app_data),
            }
            self.assertEqual(discover_transcript_path(runtime="generic", env=env), tp)

            s = build_session_envelope(
                runtime="generic", session_spec="core-model:medium", config=self.cfg, env=env
            )
            self.assertEqual(s.parent_model, "flagship-model")
            self.assertEqual(s.parent_effort, "high")
            self.assertEqual(s.declared_model, "core-model")
            self.assertEqual(s.session_source, "transcript")

    def test_discovers_via_xdg_session_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conv_id = "conv-xdg-456"
            tp = self._write_transcript(
                pathlib.Path(tmp) / "xdg_data" / "agent-harness" / "sessions" / conv_id / "transcript.jsonl",
                "core-model",
            )
            env = {"XDG_DATA_HOME": str(pathlib.Path(tmp) / "xdg_data"), "HARNESS_CONVERSATION_ID": conv_id}
            self.assertEqual(discover_transcript_path(runtime="generic", env=env), tp)

    def test_discovers_via_brain_dir_directly_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_root = pathlib.Path(tmp) / "brain"
            conv_dir = brain_root / "conv-789"
            tp = self._write_transcript(
                conv_dir / ".system_generated" / "logs" / "transcript.jsonl",
                "mini-model",
            )
            self.assertEqual(
                discover_transcript_path(env={"HARNESS_BRAIN_DIR": str(conv_dir)}),
                tp,
            )
            self.assertEqual(
                discover_transcript_path(
                    env={"HARNESS_BRAIN_DIR": str(brain_root), "HARNESS_CONVERSATION_ID": "conv-789"}
                ),
                tp,
            )
            self.assertIsNone(
                discover_transcript_path(
                    env={"HARNESS_BRAIN_DIR": str(brain_root), "HARNESS_CONVERSATION_ID": "../conv-789"}
                )
            )


if __name__ == "__main__":
    unittest.main()
