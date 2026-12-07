"""Tests for Mermaid flowchart compiler, Markdown renderer, bundled presets, and workflow insights."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from agent_harness.core.workflow_diagram import (
    LIVE_STATUS_CLASSES,
    PRESETS_DIR,
    compile_mermaid,
    list_workflow_presets,
    load_workflow_preset,
    render_workflow_markdown,
)
from agent_harness.core.workflow_insights import (
    analyze_workflow_insights,
    render_insights_text,
)
from agent_harness.core.workflows import (
    ScopeGuard,
    WorkflowDefinition,
    WorkflowGate,
    WorkflowNotFoundError,
    WorkflowStage,
    WorkflowStore,
    WorkflowValidationError,
    WorkItem,
    WorkItemStore,
    assert_valid_workflow,
    validate_workflow,
)


class TestBundledWorkflowPresets(unittest.TestCase):
    def test_list_and_validate_all_four_presets(self) -> None:
        self.assertTrue(PRESETS_DIR.is_dir())
        presets = list_workflow_presets()
        self.assertEqual(
            presets,
            ["dev-standard", "hybrid-research", "minimal", "product-full"],
        )

        for name in presets:
            with self.subTest(preset=name):
                wf = load_workflow_preset(name)
                self.assertEqual(wf.schema_version, 2)
                self.assertEqual(wf.workflow_id, name)
                self.assertEqual(validate_workflow(wf), [])
                assert_valid_workflow(wf)

                # Loading with explicit .json suffix also succeeds
                wf_ext = load_workflow_preset(f"{name}.json")
                self.assertEqual(wf_ext.to_dict(), wf.to_dict())

    def test_preset_specific_structures(self) -> None:
        minimal = load_workflow_preset("minimal")
        self.assertEqual(len(minimal.stages), 3)
        self.assertEqual(minimal.stage_ids(), ("plan", "implement", "deliver"))

        dev = load_workflow_preset("dev-standard")
        self.assertIsNotNone(dev.scope_guard)
        assert dev.scope_guard is not None
        self.assertEqual(dev.scope_guard.promote_to, "product-full")
        self.assertIn("breaking_api_change", dev.scope_guard.forbid_categories)
        self.assertTrue(dev.scope_guard.watched_paths)
        verify_stage = dev.get_stage("verify_local")
        deliver_stage = dev.get_stage("deliver_pr")
        self.assertIsNotNone(verify_stage)
        self.assertIsNotNone(deliver_stage)
        assert verify_stage is not None and deliver_stage is not None
        self.assertEqual(verify_stage.verification.get("mode"), "local")
        self.assertEqual(deliver_stage.delivery.get("strategy"), "pull-request")

        product = load_workflow_preset("product-full")
        self.assertEqual(
            product.stage_ids(),
            (
                "requirements",
                "architecture",
                "prototype",
                "human_approval",
                "plan_tasks",
                "implement",
                "verify",
                "deliver",
            ),
        )
        proto = product.get_stage("prototype")
        self.assertIsNotNone(proto)
        assert proto is not None
        self.assertTrue(proto.is_skippable)

        research = load_workflow_preset("hybrid-research")
        all_artifacts = [
            art for st in research.stages for art in st.required_artifacts
        ]
        self.assertTrue(any(a.startswith("file://") for a in all_artifacts))
        self.assertTrue(any(a.startswith("mcp://") for a in all_artifacts))
        review = research.get_stage("advisor_review")
        self.assertIsNotNone(review)
        assert review is not None
        self.assertTrue(
            any(g.type == "human_approval" and g.mode == "cli_only" for g in review.gates)
        )

    def test_invalid_and_missing_presets(self) -> None:
        with self.assertRaises(WorkflowNotFoundError):
            load_workflow_preset("does-not-exist")
        with self.assertRaises(WorkflowValidationError):
            load_workflow_preset("../capabilities")
        with self.assertRaises(WorkflowValidationError):
            load_workflow_preset("")


class TestMermaidCompilerAndMarkdown(unittest.TestCase):
    def test_static_mermaid_all_presets(self) -> None:
        for name in list_workflow_presets():
            wf = load_workflow_preset(name)
            diagram = compile_mermaid(wf)
            self.assertTrue(diagram.startswith("flowchart TD\n"), msg=name)
            self.assertIn('S_done(["Done"])', diagram)
            self.assertNotIn("classDef ", diagram)
            self.assertNotIn(":::done", diagram)
            for stage in wf.stages:
                self.assertIn(stage.actor, diagram)
                if stage.capability:
                    self.assertIn(stage.capability, diagram)
                if stage.on_reject:
                    self.assertIn('-.->|"reject"|', diagram)

    def test_mermaid_special_character_escaping_and_node_id_collisions(self) -> None:
        wf = WorkflowDefinition(
            workflow_id="escape-test",
            version=1,
            description='Handles "quotes", <tags> & pipes',
            stages=(
                WorkflowStage(
                    id="step-a",
                    name='Check "API" <v2> & Co.',
                    actor="orchestrator",
                    capability="L3",
                    required_artifacts=("file://docs/spec.md",),
                    gates=(
                        WorkflowGate(
                            type="command",
                            command='python3 -c "assert 1 < 2 and 3 > 1"',
                        ),
                    ),
                    next="step_a",
                ),
                WorkflowStage(
                    id="step_a",
                    name="Review (Final) [Gate]",
                    actor="human",
                    gates=(WorkflowGate(type="human_approval", mode="cli_only"),),
                    on_reject="step-a",
                    next="done",
                ),
            ),
        )
        assert_valid_workflow(wf)
        diagram = compile_mermaid(wf)
        # Distinct node IDs despite hyphen vs underscore collision
        self.assertIn('S_step_a["', diagram)
        self.assertIn('S_step_a_2["', diagram)
        # Escaped special characters inside double-quoted labels
        self.assertIn("&quot;API&quot;", diagram)
        self.assertIn("&lt;v2&gt;", diagram)
        self.assertIn("&amp; Co.", diagram)
        self.assertIn("human_approval (cli_only)", diagram)
        self.assertIn('S_step_a_2 -->|"approved"| S_done', diagram)
        self.assertIn('S_step_a_2 -.->|"reject"| S_step_a', diagram)

    def test_live_mermaid_all_five_status_classes(self) -> None:
        wf = WorkflowDefinition(
            workflow_id="live-demo",
            version=1,
            stages=(
                WorkflowStage(id="s1", name="Done Stage", actor="orchestrator", next="s2"),
                WorkflowStage(id="s2", name="Skipped Stage", actor="worker", optional=True, next="s3"),
                WorkflowStage(id="s3", name="Active Stage", actor="worker", capability="L3", next="s4"),
                WorkflowStage(id="s4", name="Blocked Stage", actor="human", next="s5"),
                WorkflowStage(id="s5", name="Pending Stage", actor="ci", next="done"),
            ),
        )
        item = WorkItem(
            item_id="I01",
            title="Live Test Item",
            workflow_id="live-demo",
            workflow_version=1,
            current_stage="s3",
            status="active",
            stage_statuses={
                "s1": "done",
                "s2": "grandfathered_skipped",
                "s3": "active",
                "s4": "blocked",
                "s5": "pending",
            },
            completed_stages=("s1",),
            skipped_stages={"s2": "grandfathered_skipped"},
        )

        diagram = compile_mermaid(wf, item=item, live=True)
        self.assertIn('"]:::done', diagram)
        self.assertIn('"]:::skipped', diagram)
        self.assertIn('"]:::active', diagram)
        self.assertIn('"]:::blocked', diagram)
        self.assertIn('"]:::pending', diagram)
        self.assertIn('S_done(["Done"]):::pending', diagram)
        for cls_name in LIVE_STATUS_CLASSES:
            self.assertIn(f"classDef {cls_name} ", diagram)

        # Completed item colors terminal node as done
        completed_item = WorkItem(
            item_id="I02",
            title="Done Item",
            workflow_id="live-demo",
            workflow_version=1,
            current_stage="done",
            status="completed",
            stage_statuses={"s1": "done", "s2": "skipped", "s3": "done", "s4": "done", "s5": "done"},
            completed_stages=("s1", "s3", "s4", "s5"),
        )
        completed_diagram = compile_mermaid(wf, item=completed_item, live=True)
        self.assertIn('S_done(["Done"]):::done', completed_diagram)

        # live=True without item falls back cleanly to static diagram
        static_fallback = compile_mermaid(wf, item=None, live=True)
        self.assertNotIn("classDef ", static_fallback)
        self.assertNotIn(":::active", static_fallback)

    def test_render_workflow_markdown_static_and_live(self) -> None:
        dev = load_workflow_preset("dev-standard")
        md = render_workflow_markdown(dev)
        self.assertIn("# Workflow: `dev-standard` (v1)", md)
        self.assertIn("```mermaid\nflowchart TD", md)
        self.assertIn("## Stages", md)
        self.assertIn("| # | Stage | Actor | Artifacts | Gates | Verification | Delivery | Transitions |", md)
        self.assertIn("`verify_local`", md)
        self.assertIn("`deliver_pr`", md)
        self.assertIn("mode=local", md)
        self.assertIn("strategy=pull-request", md)
        self.assertIn("## Scope Guard", md)
        self.assertIn("`product-full`", md)
        self.assertIn("`breaking_api_change`", md)
        self.assertIn("`openapi.yaml`", md)

        # Live markdown includes item block, legend, and Status column
        item = WorkItem(
            item_id="F10",
            title="Fix auth timeout",
            workflow_id="dev-standard",
            workflow_version=1,
            current_stage="verify_local",
            status="active",
            stage_statuses={
                "triage": "done",
                "plan_tasks": "done",
                "implement": "done",
                "verify_local": "active",
                "deliver_pr": "pending",
            },
            completed_stages=("triage", "plan_tasks", "implement"),
        )
        live_md = render_workflow_markdown(dev, item=item, live=True)
        self.assertIn("## Live Work Item Status", live_md)
        self.assertIn("`F10`", live_md)
        self.assertIn("| Status |", live_md)
        self.assertIn("classDef active", live_md)
        self.assertIn("Status legend:", live_md)

        # Workflow without scope guard still renders clean Scope Guard section
        minimal_md = render_workflow_markdown(load_workflow_preset("minimal"))
        self.assertIn("No scope guard restrictions are configured", minimal_md)


class TestWorkflowInsights(unittest.TestCase):
    def test_skipped_stage_detector_and_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wf_store = WorkflowStore(root / "workflows")
            product = load_workflow_preset("product-full")
            wf_store.add_workflow(product)
            item_store = WorkItemStore(root / "items", wf_store, repo_root=root)

            # Create 3 items that skip optional `prototype` stage
            created_items = []
            for idx in range(1, 4):
                it = item_store.start_item("product-full", f"Feature {idx}", item_id=f"F0{idx}")
                # Jump item directly to prototype state via WorkItem with skipped prototype
                skipped_it = WorkItem(
                    item_id=it.item_id,
                    title=it.title,
                    workflow_id="product-full",
                    workflow_version=1,
                    current_stage="human_approval",
                    status="active",
                    stage_statuses={
                        "requirements": "done",
                        "architecture": "done",
                        "prototype": "skipped",
                        "human_approval": "active",
                    },
                    completed_stages=("requirements", "architecture"),
                    skipped_stages={"prototype": "Backend-only API change"},
                    history=(
                        {
                            "event": "skipped",
                            "from_stage": "prototype",
                            "to_stage": "human_approval",
                            "reason": "Backend-only API change",
                        },
                    ),
                )
                item_store.save_item(skipped_it)
                created_items.append(skipped_it)

            # Add an item with a grandfathered_skipped stage (must NOT be counted as user skip)
            gf_item = WorkItem(
                item_id="F04",
                title="Migrated item",
                workflow_id="product-full",
                workflow_version=2,
                current_stage="implement",
                status="active",
                stage_statuses={"security_review": "grandfathered_skipped"},
                skipped_stages={"security_review": "grandfathered_skipped on migration to product-full v2"},
            )
            item_store.save_item(gf_item)

            # Also write duplicate STAGE_SKIPPED event for F01 into events.jsonl
            events_path = root / "events.jsonl"
            events_path.write_text(
                json.dumps(
                    {
                        "ts": "2026-01-01T00:00:00Z",
                        "event": "STAGE_SKIPPED",
                        "workflow_id": "product-full",
                        "stage_id": "prototype",
                        "item_id": "F01",
                        "reason": "Backend-only API change",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            wf_bytes_before = (root / "workflows" / "product-full.json").read_bytes()
            report = analyze_workflow_insights(
                events_path,
                items=root / "items",
                workflows=[product],
                min_occurrences=3,
            )
            # Strictly read-only: workflow file untouched
            self.assertFalse(report["mutated"])
            self.assertEqual(
                (root / "workflows" / "product-full.json").read_bytes(),
                wf_bytes_before,
            )

            skipped = [s for s in report["suggestions"] if s["type"] == "skipped_stage"]
            self.assertEqual(len(skipped), 1)
            entry = skipped[0]
            self.assertEqual(entry["workflow_id"], "product-full")
            self.assertEqual(entry["stage_id"], "prototype")
            # Deduplicated F01 across item.skipped_stages, item.history, and events.jsonl -> 3
            self.assertEqual(entry["occurrences"], 3)
            self.assertEqual(entry["item_ids"], ["F01", "F02", "F03"])
            self.assertTrue(entry["is_optional"])

    def test_recurring_reclassification_detector_with_common_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wf_store = WorkflowStore(root / "workflows")
            bugfix_wf = load_workflow_preset("dev-standard")
            bugfix_wf = WorkflowDefinition.from_dict({**bugfix_wf.to_dict(), "workflow_id": "bugfix"})
            feature_wf = WorkflowDefinition.from_dict(
                {**load_workflow_preset("product-full").to_dict(), "workflow_id": "feature"}
            )
            wf_store.add_workflow(bugfix_wf)
            wf_store.add_workflow(feature_wf)
            item_store = WorkItemStore(root / "items", wf_store, repo_root=root)

            items_list = []
            for idx, rel_path in enumerate(
                ["src/api/users.py", "src/api/orders.py", "src/api/billing.py"], start=1
            ):
                it = item_store.start_item(
                    "bugfix",
                    f"API bug {idx}",
                    item_id=f"B0{idx}",
                    metadata={"touched_paths": [rel_path]},
                )
                res = item_store.reclassify_item(
                    it.item_id,
                    "feature",
                    reason="Requires breaking public API contract",
                )
                items_list.append(res.item)

            # Write matching event for B01 to verify dedup against WorkItem history/metadata
            events_path = root / "events.jsonl"
            events_path.write_text(
                json.dumps(
                    {
                        "ts": "2026-01-02T00:00:00Z",
                        "event": "ITEM_RECLASSIFIED",
                        "item_id": "B01",
                        "from_workflow": "bugfix",
                        "to_workflow": "feature",
                        "touched_paths": ["src/api/users.py"],
                        "reason": "Requires breaking public API contract",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            report = analyze_workflow_insights(
                events_path,
                items=items_list,
                workflows=[bugfix_wf, feature_wf],
                min_occurrences=3,
            )
            reclasses = [
                s for s in report["suggestions"] if s["type"] == "recurring_reclassification"
            ]
            self.assertEqual(len(reclasses), 1)
            rec = reclasses[0]
            self.assertEqual(rec["from_workflow"], "bugfix")
            self.assertEqual(rec["to_workflow"], "feature")
            self.assertEqual(rec["occurrences"], 3)
            self.assertEqual(rec["common_paths"], ["src/api/**"])
            self.assertEqual(rec["item_ids"], ["B01", "B02", "B03"])
            self.assertIn("src/api/**", rec["recommendation"])

    def test_emerging_pattern_detector_multi_cluster_and_noise_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events_path = pathlib.Path(tmp) / "events.jsonl"
            raw_events = [
                # Task M01 logged twice (claimed + completed) -> must count ONCE
                {
                    "ts": "2026-01-01T10:00:00Z",
                    "event": "TASK_CLAIMED",
                    "task_id": "M01",
                    "owned_paths": ["docs/tcc/ch1.tex", "scripts/bench/run_exp1.py"],
                },
                {
                    "ts": "2026-01-01T11:00:00Z",
                    "event": "TASK_COMPLETED",
                    "task_id": "M01",
                    "owned_paths": ["docs/tcc/ch1.tex", "scripts/bench/run_exp1.py"],
                },
                # Task M02
                {
                    "ts": "2026-01-02T10:00:00Z",
                    "event": "TASK_CREATED",
                    "task_id": "M02",
                    "owned_paths": ["docs/tcc/ch2.tex", "scripts/bench/plot_metrics.py"],
                },
                # Task M03 with an extra unrelated file (noise)
                {
                    "ts": "2026-01-03T10:00:00Z",
                    "event": "TASK_CREATED",
                    "task_id": "M03",
                    "owned_paths": [
                        "docs/tcc/ch3.tex",
                        "scripts/bench/eval.py",
                        "README.md",
                    ],
                },
                # Workflow-bound task (must be excluded from manual emerging_pattern)
                {
                    "ts": "2026-01-04T10:00:00Z",
                    "event": "TASK_CREATED",
                    "task_id": "W01",
                    "workflow_id": "dev-standard",
                    "owned_paths": ["src/core/a.py"],
                },
                {
                    "ts": "2026-01-04T10:01:00Z",
                    "event": "TASK_CREATED",
                    "task_id": "W02",
                    "workflow_id": "dev-standard",
                    "owned_paths": ["src/core/b.py"],
                },
                {
                    "ts": "2026-01-04T10:02:00Z",
                    "event": "TASK_CREATED",
                    "task_id": "W03",
                    "workflow_id": "dev-standard",
                    "owned_paths": ["src/core/c.py"],
                },
            ]
            # Append a corrupt JSON line to verify graceful handling
            lines = [json.dumps(e) for e in raw_events] + ["{not valid json"]
            events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            report = analyze_workflow_insights(events_path, min_occurrences=3)
            self.assertEqual(report["events_analyzed"], len(raw_events))
            patterns = [s for s in report["suggestions"] if s["type"] == "emerging_pattern"]
            self.assertEqual(len(patterns), 1)
            pat = patterns[0]
            self.assertEqual(pat["path_clusters"], ["docs/tcc/**", "scripts/bench/**"])
            self.assertEqual(pat["occurrences"], 3)
            self.assertEqual(pat["task_ids"], ["M01", "M02", "M03"])
            self.assertTrue(pat["suggested_workflow_id"])

    def test_render_insights_text_empty_and_populated(self) -> None:
        empty_report = analyze_workflow_insights(None, min_occurrences=3)
        self.assertEqual(empty_report["counts"]["total"], 0)
        empty_text = render_insights_text(empty_report)
        self.assertIn("advisory-only", empty_text)
        self.assertIn("No recurring workflow friction", empty_text)

        with tempfile.TemporaryDirectory() as tmp:
            events_path = pathlib.Path(tmp) / "events.jsonl"
            records = [
                {"event": "STAGE_SKIPPED", "workflow_id": "feature", "stage_id": "prototype", "item_id": "F1"},
                {"event": "STAGE_SKIPPED", "workflow_id": "feature", "stage_id": "prototype", "item_id": "F2"},
                {"event": "ITEM_RECLASSIFIED", "item_id": "B1", "from_workflow": "bugfix", "to_workflow": "feature", "paths": ["src/api/a.py"]},
                {"event": "ITEM_RECLASSIFIED", "item_id": "B2", "from_workflow": "bugfix", "to_workflow": "feature", "paths": ["src/api/b.py"]},
                {"event": "TASK_CREATED", "task_id": "T1", "owned_paths": ["infra/tf/main.tf"]},
                {"event": "TASK_CREATED", "task_id": "T2", "owned_paths": ["infra/tf/vars.tf"]},
            ]
            events_path.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )

            report = analyze_workflow_insights(events_path, min_occurrences=2)
            self.assertEqual(report["counts"]["skipped_stage"], 1)
            self.assertEqual(report["counts"]["recurring_reclassification"], 1)
            self.assertEqual(report["counts"]["emerging_pattern"], 1)
            self.assertEqual(report["counts"]["total"], 3)

            rendered = render_insights_text(report)
            self.assertIn("[Skipped Stage]", rendered)
            self.assertIn("[Recurring Reclassification]", rendered)
            self.assertIn("[Emerging Pattern]", rendered)
            self.assertIn("bugfix -> feature", rendered)
            self.assertIn("infra/tf/**", rendered)

        with self.assertRaises(ValueError):
            analyze_workflow_insights(None, min_occurrences=0)


if __name__ == "__main__":
    unittest.main()
