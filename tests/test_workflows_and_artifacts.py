"""
Comprehensive unit & integration tests for V2-05:
  - `core/ports.py` v2 extensions & Protocol contracts
  - `core/artifacts.py` (`file://`, `mcp://`, `url://`, templates, SHA-256 baseline & git diff)
  - `core/workflows.py` (versioned WorkflowStore, DAG validation, WorkItemStore lifecycle,
    approval modes `chat_or_cli` vs `cli_only`, `scope_guard` + `reclassify`,
    `grandfather` vs `migrate` policies, `classify_request`, `build_stage_guide`).
"""

from __future__ import annotations

import dataclasses
import pathlib
import subprocess
import tempfile
import unittest

from agent_harness.core import security
from agent_harness.core.artifacts import (
    ArtifactError,
    build_template_vars,
    interpolate_template,
    parse_artifact_ref,
    record_attestation,
    resolve_artifact_ref,
    snapshot_file_hashes,
    verify_artifact_gate,
)
from agent_harness.core.layout import default_config_for_profile, layout_from_config
from agent_harness.core.ports import (
    ArtifactAttestation,
    ArtifactRef,
    CiCheckResult,
    CiProvider,
    DeliveryProvider,
    DeliveryResult,
    RuntimeMenu,
    RuntimeMenuSelector,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.core.workflows import (
    ApprovalModeError,
    GateFailedError,
    ScopeGuard,
    WorkflowDefinition,
    WorkflowGate,
    WorkflowStage,
    WorkflowStore,
    WorkflowValidationError,
    WorkItemStore,
    build_stage_guide,
    classify_request,
    validate_workflow,
)


def _init_git_repo(path: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True)


def _git_commit_all(path: pathlib.Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=str(path), check=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(path),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_bugfix_workflow() -> WorkflowDefinition:
    return WorkflowDefinition(
        workflow_id="bugfix",
        version=1,
        description="Internal bug fix that preserves public API contracts and UX flows.",
        applies_to=("bugfix", "fix", "hotfix"),
        scope_guard=ScopeGuard(
            description="Must not introduce breaking API changes or UX flow changes.",
            forbid_categories=("breaking_api_change", "ux_flow_change", "new_schema_entity"),
            watched_paths=("openapi.yaml", "src/routes/**", "migrations/**"),
            promote_to="feature",
            policy="recommend_or_announce",
        ),
        stages=(
            WorkflowStage(
                id="investigate",
                name="Root Cause Investigation",
                actor="orchestrator",
                gates=(WorkflowGate(type="plan_exists", path="file://{{docs_dir}}/plans/{{id}}.md"),),
                next="implement",
            ),
            WorkflowStage(
                id="implement",
                name="Isolated Implementation",
                actor="worker",
                mode="isolated_worktree",
                capability="L3",
                next="verify_local",
            ),
            WorkflowStage(
                id="verify_local",
                name="Local Verification",
                actor="worker",
                verification={"mode": "local", "commands_from": "task.verify_commands"},
                next="deliver_pr",
            ),
            WorkflowStage(
                id="deliver_pr",
                name="Deliver Pull Request",
                actor="orchestrator",
                delivery={
                    "strategy": "pull-request",
                    "merge_owner": "human",
                    "dependent_policy": "wait_for_merge",
                },
                verification={"mode": "ci", "workflows": ["ci.yml"]},
                next="done",
            ),
        ),
    )


def _make_feature_workflow() -> WorkflowDefinition:
    return WorkflowDefinition(
        workflow_id="feature",
        version=1,
        description="Full product feature flow with requirements, prototype, approval, and tasks.",
        applies_to=("feature", "product", "redesign"),
        stages=(
            WorkflowStage(
                id="intake",
                name="Feature Intake",
                actor="orchestrator",
                gates=(WorkflowGate(type="artifact_exists", path="file://{{docs_dir}}/plans/{{id}}.md"),),
                next="requirements",
            ),
            WorkflowStage(
                id="requirements",
                name="Requirements & Architecture",
                actor="orchestrator",
                required_artifacts=("file://{{docs_dir}}/requirements.md",),
                gates=(WorkflowGate(type="artifact_modified", path="file://{{docs_dir}}/requirements.md"),),
                next="prototype",
            ),
            WorkflowStage(
                id="prototype",
                name="Prototype & Human Signoff",
                actor="worker",
                capability="L3",
                gates=(
                    WorkflowGate(type="artifact_exists", path="file://{{docs_dir}}/prototypes/{{id}}.*"),
                    WorkflowGate(type="human_approval", prompt="Approve prototype before coding?"),
                ),
                on_reject="requirements",
                next="plan_tasks",
            ),
            WorkflowStage(
                id="plan_tasks",
                name="Break Down Parallel Tasks",
                actor="orchestrator",
                gates=(WorkflowGate(type="tasks_registered_and_valid"),),
                next="implement",
            ),
            WorkflowStage(
                id="implement",
                name="Execute Tasks",
                actor="worker",
                mode="isolated_worktree",
                gates=(WorkflowGate(type="all_tasks_delivered"),),
                next="done",
            ),
        ),
    )


# ---------------------------------------------------------------------------
# 1. Ports v2 Extensions & Backwards Compatibility
# ---------------------------------------------------------------------------


class TestPortsV2Extensions(unittest.TestCase):
    def test_task_status_v2_semantics(self) -> None:
        self.assertEqual(TaskStatus.coerce("awaiting_review"), TaskStatus.AWAITING_REVIEW)
        self.assertEqual(TaskStatus.coerce("pr_open"), TaskStatus.PR_OPEN)
        self.assertEqual(TaskStatus.coerce("delivered"), TaskStatus.DELIVERED)

        # MERGED, DONE, DELIVERED unlock dependents; AWAITING_REVIEW and PR_OPEN do NOT.
        self.assertTrue(TaskStatus.MERGED.unlocks_dependents)
        self.assertTrue(TaskStatus.DONE.unlocks_dependents)
        self.assertTrue(TaskStatus.DELIVERED.unlocks_dependents)
        self.assertTrue(TaskStatus.DELIVERED.is_terminal)

        self.assertFalse(TaskStatus.AWAITING_REVIEW.unlocks_dependents)
        self.assertFalse(TaskStatus.AWAITING_REVIEW.is_terminal)
        self.assertFalse(TaskStatus.PR_OPEN.unlocks_dependents)
        self.assertFalse(TaskStatus.PR_OPEN.is_terminal)

    def test_task_spec_v2_fields_backwards_compatible(self) -> None:
        legacy = TaskSpec.from_dict({"id": "T01", "title": "Legacy task"})
        self.assertEqual(legacy.repo, "")
        self.assertEqual(legacy.cross_repo_refs, ())
        self.assertEqual(legacy.workflow_id, "")
        self.assertEqual(legacy.pr_url, "")
        self.assertIsNone(legacy.pr_number)
        self.assertEqual(legacy.delivery_status, "")

        v2 = TaskSpec(
            id="T02",
            title="Multi-repo PR task",
            repo="api-repo",
            cross_repo_refs=("shared-proto@main:proto/order.proto",),
            workflow_id="feature",
            pr_url="https://github.com/org/api/pull/42",
            pr_number=42,
            delivery_status="pr_open",
        )
        self.assertEqual(TaskSpec.from_dict(v2.to_dict()), v2)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            v2.repo = "mutated"  # type: ignore[misc]

    def test_verification_receipt_ci_evidence_preserves_legacy_hmac(self) -> None:
        key = b"a" * 64
        receipt_legacy = VerificationReceipt(
            task_id="T10",
            agent_id="worker-1",
            attempt=1,
            verified_at="2026-12-07T19:00:00Z",
            head_sha="1" * 40,
            tree_sha="2" * 40,
            commands=("python3 -m unittest",),
            passed=True,
            exit_codes=(0,),
        )
        # Empty ci_evidence MUST be omitted from to_dict() so HMACs never shift.
        self.assertNotIn("ci_evidence", receipt_legacy.to_dict())
        signed_legacy = security.sign_receipt(receipt_legacy, key)
        self.assertTrue(security.receipt_signature_valid(signed_legacy, key))

        # Populated ci_evidence IS included, frozen, signed, and round-trips cleanly.
        receipt_ci = VerificationReceipt(
            task_id="T10",
            agent_id="worker-1",
            attempt=1,
            verified_at="2026-12-07T19:00:00Z",
            head_sha="1" * 40,
            tree_sha="2" * 40,
            commands=("python3 -m unittest",),
            passed=True,
            exit_codes=(0,),
            ci_evidence={"provider": "github", "head_sha": "1" * 40, "passed": True},
        )
        self.assertIn("ci_evidence", receipt_ci.to_dict())
        self.assertEqual(VerificationReceipt.from_dict(receipt_ci.to_dict()), receipt_ci)
        signed_ci = security.sign_receipt(receipt_ci, key)
        self.assertTrue(security.receipt_signature_valid(signed_ci, key))
        self.assertNotEqual(signed_ci.hmac_sha256, signed_legacy.hmac_sha256)

    def test_v2_value_objects_and_protocols(self) -> None:
        ref = ArtifactRef(uri="mcp://notion/page/req-1", scheme="mcp", path_or_target="notion/page/req-1")
        self.assertEqual(ArtifactRef.from_dict(ref.to_dict()), ref)

        att = ArtifactAttestation(
            uri=ref.uri,
            attested_at="2026-12-07T19:05:00Z",
            actor="orchestrator",
            summary="Updated checkout requirements",
            version="v4",
            metadata={"page_id": "req-1"},
        )
        self.assertEqual(ArtifactAttestation.from_dict(att.to_dict()), att)

        delivery = DeliveryResult(
            strategy="pull-request",
            task_id="T05",
            branch="task/t05",
            merged=False,
            pr_number=17,
            pr_url="https://github.com/org/repo/pull/17",
            status="pr_open",
            details={"base": "main"},
        )
        self.assertEqual(DeliveryResult.from_dict(delivery.to_dict()), delivery)

        ci = CiCheckResult(
            provider="github",
            run_id="99123",
            workflow_name="ci.yml",
            conclusion="success",
            head_sha="f" * 40,
            run_url="https://github.com/org/repo/actions/runs/99123",
            passed=True,
        )
        self.assertEqual(CiCheckResult.from_dict(ci.to_dict()), ci)

        menu = RuntimeMenu(
            runtime="generic-cli",
            registered_at="2026-12-07T19:00:00Z",
            session_model="model-standard-1",
            session_class="standard",
            session_effort="high",
            can_override_effort=True,
            selectors=(
                RuntimeMenuSelector(name="eco", model_class="economy", fixed_effort="low"),
                RuntimeMenuSelector(name="inherit", is_inherit=True),
            ),
        )
        self.assertEqual(RuntimeMenu.from_dict(menu.to_dict()), menu)

        class _FakeDelivery:
            def deliver(self, task, *, branch, **kwargs):
                return delivery

            def sync_status(self, task, *, branch="", pr_number=None, pr_url=""):
                return delivery

        class _FakeCi:
            def trigger_or_watch(self, *, branch, head_sha, workflows=(), timeout_sec=600, poll_interval_sec=10):
                return [ci]

            def get_status(self, *, branch, head_sha, workflows=()):
                return [ci]

        class _Broken:
            pass

        self.assertIsInstance(_FakeDelivery(), DeliveryProvider)
        self.assertIsInstance(_FakeCi(), CiProvider)
        self.assertNotIsInstance(_Broken(), DeliveryProvider)
        self.assertNotIsInstance(_Broken(), CiProvider)


# ---------------------------------------------------------------------------
# 2. Artifacts Module Tests (`file://`, `mcp://`, `url://`)
# ---------------------------------------------------------------------------


class TestArtifactsModule(unittest.TestCase):
    def test_parse_artifact_ref_valid_and_invalid(self) -> None:
        f_ref = parse_artifact_ref("file://docs/requirements.md")
        self.assertEqual(f_ref.scheme, "file")
        self.assertEqual(f_ref.path_or_target, "docs/requirements.md")

        bare = parse_artifact_ref("docs/requirements.md")
        self.assertEqual(bare.uri, "file://docs/requirements.md")
        self.assertEqual(bare.scheme, "file")

        m_ref = parse_artifact_ref("mcp://notion/page/req-checkout")
        self.assertEqual(m_ref.scheme, "mcp")
        self.assertEqual(m_ref.path_or_target, "notion/page/req-checkout")

        u_ref = parse_artifact_ref("url://https://docs.google.com/document/d/123")
        self.assertEqual(u_ref.scheme, "url")
        self.assertEqual(u_ref.path_or_target, "https://docs.google.com/document/d/123")

        for bad in (
            "",
            "   ",
            "ftp://example.com/a.txt",
            "file://",
            "mcp://",
            "mcp://notion/with spaces",
            "url://",
            "url://not-a-valid-http-url",
        ):
            with self.assertRaises(ArtifactError, msg=f"Expected failure for {bad!r}"):
                parse_artifact_ref(bad)

        with self.assertRaises(ArtifactError):
            parse_artifact_ref("docs/bare.md", allow_bare_file=False)

    def test_template_interpolation_with_layout_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            cfg = default_config_for_profile(root, "in-repo-hidden")
            layout = layout_from_config(root, cfg)
            tvars = build_template_vars(layout=layout, item_id="F07")

            self.assertEqual(tvars["{{repo_root}}"], str(root))
            self.assertEqual(tvars["{{harness_home}}"], str(root / ".harness"))
            self.assertEqual(tvars["{{docs_dir}}"], str(root / ".harness" / "docs"))
            self.assertEqual(tvars["{{tasks_dir}}"], str(root / ".harness" / "tasks"))
            self.assertEqual(tvars["{{id}}"], "F07")
            self.assertEqual(tvars["{{item_id}}"], "F07")

            resolved = resolve_artifact_ref("file://{{docs_dir}}/prototypes/{{item_id}}-lowfi.html", tvars)
            self.assertEqual(resolved.path_or_target, str(root / ".harness" / "docs" / "prototypes" / "F07-lowfi.html"))
            self.assertEqual(
                interpolate_template("plan {{id}} in {{tasks_dir}}", tvars),
                f"plan F07 in {root / '.harness' / 'tasks'}",
            )

    def test_file_gate_exists_glob_and_sha256_baseline_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            docs = root / "docs"
            protos = docs / "prototypes"
            protos.mkdir(parents=True)
            req_file = docs / "requirements.md"
            req_file.write_text("# v1 requirements\n", encoding="utf-8")

            tvars = build_template_vars(repo_root=root, docs_dir=docs, item_id="F01")

            # Glob does not match yet
            r_miss = verify_artifact_gate(
                "file://{{docs_dir}}/prototypes/{{id}}.*",
                gate_type="artifact_exists",
                variables=tvars,
                repo_root=root,
            )
            self.assertFalse(r_miss.passed)

            # Create matching prototype file (and an unrelated nested file to verify `*` doesn't cross `/`)
            (protos / "nested").mkdir()
            (protos / "nested" / "F01.html").write_text("nested", encoding="utf-8")
            r_still_miss = verify_artifact_gate(
                "file://{{docs_dir}}/prototypes/{{id}}.*",
                gate_type="artifact_exists",
                variables=tvars,
                repo_root=root,
            )
            self.assertFalse(r_still_miss.passed)

            (protos / "F01.html").write_text("<html>proto</html>", encoding="utf-8")
            r_hit = verify_artifact_gate(
                "file://{{docs_dir}}/prototypes/{{id}}.*",
                gate_type="artifact_exists",
                variables=tvars,
                repo_root=root,
            )
            self.assertTrue(r_hit.passed)
            self.assertEqual(len(r_hit.matched_paths), 1)

            # SHA-256 baseline check: unchanged fails, edited passes
            baseline = snapshot_file_hashes(["file://{{docs_dir}}/requirements.md"], repo_root=root, variables=tvars)
            r_unmod = verify_artifact_gate(
                "file://{{docs_dir}}/requirements.md",
                gate_type="artifact_modified",
                variables=tvars,
                repo_root=root,
                baseline_hashes=baseline,
            )
            self.assertFalse(r_unmod.passed)

            req_file.write_text("# v2 updated requirements\n", encoding="utf-8")
            r_mod = verify_artifact_gate(
                "file://{{docs_dir}}/requirements.md",
                gate_type="artifact_modified",
                variables=tvars,
                repo_root=root,
                baseline_hashes=baseline,
            )
            self.assertTrue(r_mod.passed)

    def test_file_gate_modified_via_git_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            _init_git_repo(root)
            docs = root / "docs"
            docs.mkdir()
            req = docs / "requirements.md"
            req.write_text("initial\n", encoding="utf-8")
            base_sha = _git_commit_all(root, "initial commit")

            # Clean repo -> not modified
            r_clean = verify_artifact_gate(
                "file://docs/requirements.md",
                gate_type="artifact_modified",
                repo_root=root,
            )
            self.assertFalse(r_clean.passed)

            # Unstaged edit -> detected by git status
            req.write_text("updated in working tree\n", encoding="utf-8")
            r_dirty = verify_artifact_gate(
                "file://docs/requirements.md",
                gate_type="artifact_modified",
                repo_root=root,
            )
            self.assertTrue(r_dirty.passed)

            # Committed edit -> detected via git_base_ref
            _git_commit_all(root, "update requirements")
            r_committed = verify_artifact_gate(
                "file://docs/requirements.md",
                gate_type="artifact_modified",
                repo_root=root,
                git_base_ref=base_sha,
            )
            self.assertTrue(r_committed.passed)

    def test_mcp_and_url_gates(self) -> None:
        mcp_uri = "mcp://notion/page/req-checkout"
        # Missing attestation -> fails
        r_missing = verify_artifact_gate(mcp_uri, gate_type="artifact_attested")
        self.assertFalse(r_missing.passed)

        # Incomplete attestation (no summary/version) rejected by record_attestation
        with self.assertRaises(ArtifactError):
            record_attestation(mcp_uri, actor="orchestrator")

        att = record_attestation(
            mcp_uri,
            actor="orchestrator",
            summary="Added payment retry section",
            version="rev-12",
        )
        r_ok = verify_artifact_gate(mcp_uri, gate_type="artifact_attested", attestations=[att])
        self.assertTrue(r_ok.passed)
        self.assertEqual(r_ok.attestation, att)

        # Optional human approval requirement on MCP artifact
        r_need_human = verify_artifact_gate(
            mcp_uri,
            gate_type="artifact_attested",
            attestations=[att],
            require_human_approval=True,
            human_approved=False,
        )
        self.assertFalse(r_need_human.passed)
        r_human_ok = verify_artifact_gate(
            mcp_uri,
            gate_type="artifact_attested",
            attestations=[att],
            require_human_approval=True,
            human_approved=True,
        )
        self.assertTrue(r_human_ok.passed)

        # url:// gate
        url_uri = "url://https://docs.google.com/document/d/abc123"
        r_url_fail = verify_artifact_gate(url_uri, gate_type="artifact_exists")
        self.assertFalse(r_url_fail.passed)
        self.assertEqual(r_url_fail.details["url"], "https://docs.google.com/document/d/abc123")

        r_url_human = verify_artifact_gate(url_uri, gate_type="artifact_exists", human_approved=True)
        self.assertTrue(r_url_human.passed)

        url_att = record_attestation(url_uri, actor="human", summary="Reviewed Google Doc")
        r_url_att = verify_artifact_gate(url_uri, gate_type="artifact_exists", attestations=[url_att])
        self.assertTrue(r_url_att.passed)

        r_url_strict = verify_artifact_gate(
            url_uri,
            gate_type="artifact_exists",
            attestations=[url_att],
            require_human_approval=True,
            human_approved=False,
        )
        self.assertFalse(r_url_strict.passed)


# ---------------------------------------------------------------------------
# 3. Workflow Store, Validation & Evolution Tests
# ---------------------------------------------------------------------------


class TestWorkflowStoreAndValidation(unittest.TestCase):
    def test_dag_and_transition_validation(self) -> None:
        # Valid workflows pass cleanly (including backward on_reject loop!)
        self.assertEqual(validate_workflow(_make_bugfix_workflow()), [])
        self.assertEqual(validate_workflow(_make_feature_workflow()), [])

        # Unknown next target
        bad_next = WorkflowDefinition(
            workflow_id="bad-next",
            stages=(WorkflowStage(id="s1", name="One", next="nonexistent"),),
        )
        errs = validate_workflow(bad_next)
        self.assertTrue(any("unknown 'next'" in e for e in errs))

        # Unknown on_reject target
        bad_reject = WorkflowDefinition(
            workflow_id="bad-reject",
            stages=(WorkflowStage(id="s1", name="One", on_reject="ghost", next="done"),),
        )
        errs = validate_workflow(bad_reject)
        self.assertTrue(any("unknown 'on_reject'" in e for e in errs))

        # Forward next cycle (s1 -> s2 -> s1)
        cyclic = WorkflowDefinition(
            workflow_id="cyclic",
            stages=(
                WorkflowStage(id="s1", name="One", next="s2"),
                WorkflowStage(id="s2", name="Two", next="s1"),
            ),
        )
        errs = validate_workflow(cyclic)
        self.assertTrue(any("cycle" in e.lower() for e in errs))

        # Disconnected unreachable orphan stage
        orphan = WorkflowDefinition(
            workflow_id="orphan",
            stages=(
                WorkflowStage(id="s1", name="One", next="done"),
                WorkflowStage(id="s2", name="Orphan", next="done"),
            ),
        )
        errs = validate_workflow(orphan)
        self.assertTrue(any("Unreachable" in e for e in errs))

    def test_versioned_storage_and_immutable_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkflowStore(pathlib.Path(tmp) / "workflows")
            wf_v1 = _make_bugfix_workflow()
            store.add_workflow(wf_v1)

            self.assertEqual(store.list_versions("bugfix"), [1])
            self.assertTrue(store.history_path("bugfix", 1).is_file())

            # Edit bumps v1 -> v2 and adds a security review stage after verify_local
            sec_stage = WorkflowStage(
                id="security_review",
                name="Security Review",
                actor="orchestrator",
                optional=True,
                gates=(WorkflowGate(type="human_approval", prompt="Security check passed?"),),
            )
            wf_v2 = store.edit_workflow(
                "bugfix",
                add_stage=sec_stage,
                after_stage="verify_local",
            )
            self.assertEqual(wf_v2.version, 2)
            self.assertEqual(
                wf_v2.stage_ids(),
                ("investigate", "implement", "verify_local", "security_review", "deliver_pr"),
            )
            self.assertEqual(wf_v2.get_stage("verify_local").next, "security_review")
            self.assertEqual(wf_v2.get_stage("security_review").next, "deliver_pr")
            self.assertEqual(store.list_versions("bugfix"), [1, 2])

            # v1 immutable snapshot is untouched!
            loaded_v1 = store.require_workflow("bugfix", version=1)
            self.assertEqual(
                loaded_v1.stage_ids(),
                ("investigate", "implement", "verify_local", "deliver_pr"),
            )

            # Attempting to overwrite v1 snapshot with mutated content fails
            tampered_v1 = dataclasses.replace(wf_v1, description="tampered")
            with self.assertRaises(WorkflowValidationError):
                store.save_workflow(tampered_v1, write_snapshot=True)

            # Removing a stage bumps to v3 and rewires transitions cleanly
            wf_v3 = store.edit_workflow("bugfix", remove_stage="security_review")
            self.assertEqual(wf_v3.version, 3)
            self.assertEqual(wf_v3.get_stage("verify_local").next, "deliver_pr")


# ---------------------------------------------------------------------------
# 4. WorkItemStore Lifecycle, Approval Modes, Scope Guard, Reclassify & Migrate
# ---------------------------------------------------------------------------


class TestWorkItemEngine(unittest.TestCase):
    def _setup_env(self, tmp: str, *, approval_mode: str = "chat_or_cli"):
        root = pathlib.Path(tmp).resolve()
        cfg = default_config_for_profile(root, "in-repo-tracked")
        cfg["human_approval"] = {"mode": approval_mode}
        layout = layout_from_config(root, cfg)
        layout.docs_dir.mkdir(parents=True, exist_ok=True)
        layout.tasks_dir.mkdir(parents=True, exist_ok=True)
        wf_store = WorkflowStore.from_layout(layout)
        wf_store.add_workflow(_make_bugfix_workflow())
        wf_store.add_workflow(_make_feature_workflow())
        item_store = WorkItemStore.from_layout(layout, workflow_store=wf_store)
        return root, layout, wf_store, item_store

    def test_full_feature_lifecycle_with_reject_and_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp, approval_mode="chat_or_cli")
            plans = layout.docs_dir / "plans"
            protos = layout.docs_dir / "prototypes"
            plans.mkdir(parents=True)
            protos.mkdir(parents=True)
            req_doc = layout.docs_dir / "requirements.md"
            req_doc.write_text("# Baseline requirements\n", encoding="utf-8")

            item = store.start_item("feature", "New Checkout Flow", item_id="F01", request="Build new checkout UX")
            self.assertEqual(item.current_stage, "intake")
            self.assertEqual(item.workflow_version, 1)

            # Gate fails before plan exists
            res_fail = store.advance_item("F01")
            self.assertFalse(res_fail.advanced)
            self.assertEqual(res_fail.to_stage, "intake")

            # Create plan -> intake passes -> requirements
            (plans / "F01.md").write_text("# Checkout Plan\n", encoding="utf-8")
            res1 = store.advance_item("F01")
            self.assertTrue(res1.advanced)
            self.assertEqual(res1.to_stage, "requirements")

            # Requirements gate fails until requirements.md is modified after stage start
            res_unmod = store.advance_item("F01")
            self.assertFalse(res_unmod.advanced)

            req_doc.write_text("# Baseline requirements\n\n## Checkout v2\n", encoding="utf-8")
            res2 = store.advance_item("F01")
            self.assertTrue(res2.advanced)
            self.assertEqual(res2.to_stage, "prototype")

            # Prototype stage: create artifact, still fails without human approval
            (protos / "F01.html").write_text("<h1>Checkout Prototype</h1>", encoding="utf-8")
            res_no_approval = store.advance_item("F01")
            self.assertFalse(res_no_approval.advanced)

            # Human rejects prototype -> jumps back to `requirements`!
            rej = store.reject_item("F01", reason="Needs mobile layout adjustments")
            self.assertTrue(rej.advanced)
            self.assertEqual(rej.from_stage, "prototype")
            self.assertEqual(rej.to_stage, "requirements")
            self.assertEqual(rej.item.current_stage, "requirements")
            self.assertEqual(rej.item.stage_statuses["requirements"], "active")
            self.assertEqual(rej.item.stage_statuses["prototype"], "pending")

            # Update requirements again -> advance to prototype -> approve via chat (allowed in chat_or_cli)
            req_doc.write_text("# Baseline requirements\n\n## Checkout v2 (mobile)\n", encoding="utf-8")
            self.assertTrue(store.advance_item("F01").advanced)
            approved = store.approve_item("F01", actor="human", via="chat", note="Looks great!")
            self.assertIn("prototype", approved.approvals)

            res3 = store.advance_item("F01")
            self.assertTrue(res3.advanced)
            self.assertEqual(res3.to_stage, "plan_tasks")

            # plan_tasks gate: fails without tasks, passes once tasks linked
            self.assertFalse(store.advance_item("F01").advanced)
            store.link_tasks("F01", ["T01", "T02"])
            res4 = store.advance_item("F01")
            self.assertTrue(res4.advanced)
            self.assertEqual(res4.to_stage, "implement")

            # implement gate: all_tasks_delivered callback completes item
            self.assertFalse(store.advance_item("F01").advanced)
            res5 = store.advance_item(
                "F01",
                tasks_delivered_checker=lambda it: (len(it.task_ids) == 2, "2/2 delivered"),
            )
            self.assertTrue(res5.advanced)
            self.assertEqual(res5.to_stage, "done")
            self.assertEqual(res5.item.status, "completed")

    def test_approval_mode_cli_only_rejects_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp, approval_mode="cli_only")
            wf_store.add_workflow(
                WorkflowDefinition(
                    workflow_id="release",
                    stages=(
                        WorkflowStage(
                            id="signoff",
                            name="Production Release Signoff",
                            actor="human",
                            gates=(WorkflowGate(type="human_approval", prompt="Approve production release?"),),
                            next="done",
                        ),
                    ),
                )
            )
            store.start_item("release", "Release v2.0", item_id="R01")

            # Chat approval MUST be rejected under cli_only!
            with self.assertRaises(ApprovalModeError):
                store.approve_item("R01", actor="orchestrator", via="chat")

            # Inline chat approval passed to advance_item MUST also fail!
            res_inline_chat = store.advance_item("R01", approvals={"via": "chat", "actor": "orchestrator"})
            self.assertFalse(res_inline_chat.advanced)

            # Explicit CLI approval succeeds
            store.approve_item("R01", actor="human", via="cli", note="Verified in terminal")
            res_ok = store.advance_item("R01")
            self.assertTrue(res_ok.advanced)
            self.assertEqual(res_ok.item.status, "completed")

    def test_optional_stage_skip_and_command_and_mcp_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp)
            wf_store.add_workflow(
                WorkflowDefinition(
                    workflow_id="hybrid-thesis",
                    description="Synchronize thesis chapter over MCP and benchmark code locally.",
                    applies_to=("thesis", "research", "experiment"),
                    stages=(
                        WorkflowStage(
                            id="hypothesis",
                            name="Define Hypothesis in Overleaf",
                            actor="orchestrator",
                            gates=(
                                WorkflowGate(type="artifact_attested", uri="mcp://overleaf/project/tcc/cap3.tex"),
                            ),
                            next="optional_polish",
                        ),
                        WorkflowStage(
                            id="optional_polish",
                            name="Optional Formatting Polish",
                            actor="orchestrator",
                            optional=True,
                            gates=(WorkflowGate(type="command", command="echo should-not-need"),),
                            next="benchmark",
                        ),
                        WorkflowStage(
                            id="benchmark",
                            name="Run Benchmark",
                            actor="worker",
                            gates=(WorkflowGate(type="command", command="python3 bench.py {{item_id}}"),),
                            next="done",
                        ),
                    ),
                )
            )
            store.start_item("hybrid-thesis", "Chapter 3 Experiment", item_id="TH01")

            # Cannot skip required stage
            skip_fail = store.advance_item("TH01", skip_optional=True)
            self.assertFalse(skip_fail.advanced)
            with self.assertRaises(GateFailedError):
                store.advance_item("TH01", skip_optional=True, raise_on_failure=True)

            # Attest MCP artifact and advance
            att = record_attestation(
                "mcp://overleaf/project/tcc/cap3.tex",
                actor="orchestrator",
                summary="Drafted hypothesis section 3.2",
                version="commit-44",
            )
            r1 = store.advance_item("TH01", attestations=[att])
            self.assertTrue(r1.advanced)
            self.assertEqual(r1.to_stage, "optional_polish")

            # Skip optional stage with reason
            r2 = store.advance_item("TH01", skip_optional=True, skip_reason="Draft still in progress")
            self.assertTrue(r2.advanced)
            self.assertTrue(r2.skipped)
            self.assertEqual(r2.to_stage, "benchmark")
            self.assertEqual(r2.item.stage_statuses["optional_polish"], "skipped")
            self.assertEqual(r2.item.skipped_stages["optional_polish"], "Draft still in progress")

            # Command gate with injectable runner
            seen_cmds: list[str] = []
            r3_fail = store.advance_item("TH01", command_runner=lambda cmd, cwd: (1, "boom"))
            self.assertFalse(r3_fail.advanced)

            def _ok_runner(cmd: str, cwd: pathlib.Path):
                seen_cmds.append(cmd)
                return (0, "metrics ok")

            r3_ok = store.advance_item("TH01", command_runner=_ok_runner)
            self.assertTrue(r3_ok.advanced)
            self.assertEqual(seen_cmds, ["python3 bench.py TH01"])
            self.assertEqual(r3_ok.item.status, "completed")

    def test_scope_guard_and_reclassify_bugfix_to_feature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp)
            plans = layout.docs_dir / "plans"
            plans.mkdir(parents=True)
            (plans / "B01.md").write_text("# Root cause notes\n", encoding="utf-8")

            store.start_item("bugfix", "Fix login crash", item_id="B01", request="Fix crash on login")
            store.record_item_attestation(
                "B01",
                "mcp://linear/issue/ENG-99",
                actor="orchestrator",
                summary="Linked crash report",
            )
            # Advance investigate -> implement
            r1 = store.advance_item("B01")
            self.assertTrue(r1.advanced)
            self.assertEqual(r1.to_stage, "implement")

            # Internal path stays in scope
            ok_scope = store.check_scope_guard("B01", touched_paths=("src/auth/internal.py",))
            self.assertTrue(ok_scope.in_scope)

            # Breaking API category + watched path trigger scope guard!
            bad_scope = store.check_scope_guard(
                "B01",
                categories=("breaking_api_change",),
                touched_paths=("src/routes/auth.py", "openapi.yaml"),
            )
            self.assertFalse(bad_scope.in_scope)
            self.assertEqual(bad_scope.promote_to, "feature")
            self.assertIn("breaking_api_change", bad_scope.violated_categories)
            self.assertEqual(set(bad_scope.matched_watched_paths), {"openapi.yaml", "src/routes/auth.py"})

            # Reclassify bugfix -> feature
            reclass = store.reclassify_item(
                "B01",
                "feature",
                reason="Root cause requires splitting public API and redesigning login UX",
            )
            self.assertTrue(reclass.advanced)
            item = reclass.item
            self.assertEqual(item.workflow_id, "feature")
            self.assertEqual(item.current_stage, "intake")  # Missing earlier stages inserted!
            # Preserves completed context, attestations, request, and history
            self.assertIn("investigate", item.completed_stages)
            self.assertEqual(len(item.attestations), 1)
            self.assertEqual(item.attestations[0].uri, "mcp://linear/issue/ENG-99")
            self.assertEqual(item.request, "Fix crash on login")
            self.assertTrue(any(ev.get("event") == "reclassified" for ev in item.history))
            self.assertEqual(item.stage_statuses["intake"], "active")
            self.assertEqual(item.stage_statuses["requirements"], "pending")
            self.assertEqual(item.stage_statuses["prototype"], "pending")

    def test_migrate_items_grandfather_and_migrate_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp)
            plans = layout.docs_dir / "plans"
            plans.mkdir(parents=True)
            (plans / "M01.md").write_text("# Plan M01\n", encoding="utf-8")
            (plans / "M02.md").write_text("# Plan M02\n", encoding="utf-8")

            # Start two items on bugfix v1 and advance both to `implement`
            store.start_item("bugfix", "Item One", item_id="M01")
            store.start_item("bugfix", "Item Two", item_id="M02")
            self.assertTrue(store.advance_item("M01").advanced)
            self.assertTrue(store.advance_item("M02").advanced)
            self.assertEqual(store.require_item("M01").current_stage, "implement")

            # Evolve bugfix v1 -> v2: insert `triage` BEFORE `implement` and `security_scan` AFTER `implement`
            wf_store.edit_workflow(
                "bugfix",
                add_stage=WorkflowStage(id="triage", name="Triage", actor="orchestrator"),
                after_stage="investigate",
            )
            wf_v3 = wf_store.edit_workflow(
                "bugfix",
                add_stage=WorkflowStage(id="security_scan", name="Security Scan", actor="ci"),
                after_stage="implement",
            )
            self.assertEqual(wf_v3.version, 3)

            # Strategy A: grandfather keeps items on v1 with zero disruption
            gf_report = store.migrate_items_to_version("bugfix", 3, policy="grandfather")
            self.assertEqual(gf_report["policy"], "grandfather")
            self.assertEqual(set(gf_report["grandfathered"]), {"M01", "M02"})
            self.assertEqual(store.require_item("M01").workflow_version, 1)

            # Strategy B: migrate moves items to v3; earlier stage `triage` -> grandfathered_skipped,
            # later stage `security_scan` -> pending (automatically enters the path!)
            mig_report = store.migrate_items_to_version("bugfix", 3, policy="migrate")
            self.assertEqual(set(mig_report["migrated"]), {"M01", "M02"})
            m01 = store.require_item("M01")
            self.assertEqual(m01.workflow_version, 3)
            self.assertEqual(m01.current_stage, "implement")
            self.assertEqual(m01.stage_statuses["investigate"], "done")
            self.assertEqual(m01.stage_statuses["triage"], "grandfathered_skipped")
            self.assertEqual(m01.stage_statuses["implement"], "active")
            self.assertEqual(m01.stage_statuses["security_scan"], "pending")

            # Now rename/remove `implement` -> `code_fix` in v4
            def _rename_implement(wf: WorkflowDefinition) -> WorkflowDefinition:
                new_stages = []
                for st in wf.stages:
                    if st.id == "implement":
                        new_stages.append(dataclasses.replace(st, id="code_fix", name="Code Fix"))
                    elif st.next == "implement":
                        new_stages.append(dataclasses.replace(st, next="code_fix"))
                    else:
                        new_stages.append(st)
                return dataclasses.replace(wf, stages=tuple(new_stages))

            wf_v4 = wf_store.edit_workflow("bugfix", updater=_rename_implement)
            self.assertEqual(wf_v4.version, 4)

            # Migrating without stage_map MUST fail explicitly
            with self.assertRaises(WorkflowValidationError):
                store.migrate_items_to_version("bugfix", 4, policy="migrate")

            # Migrating with explicit stage_map succeeds
            mig_v4 = store.migrate_items_to_version(
                "bugfix",
                4,
                policy="migrate",
                stage_map={"implement": "code_fix"},
            )
            self.assertEqual(set(mig_v4["migrated"]), {"M01", "M02"})
            self.assertEqual(store.require_item("M01").current_stage, "code_fix")

    def test_classify_request_and_build_stage_guide(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp, approval_mode="cli_only")
            research_wf = WorkflowDefinition(
                workflow_id="hybrid-research",
                description="Synchronize thesis chapters, experiments, and benchmarks.",
                applies_to=("research", "thesis", "experiment"),
                stages=(WorkflowStage(id="draft", name="Draft Chapter", next="done"),),
            )
            wf_store.add_workflow(research_wf)
            all_wfs = wf_store.list_workflows()

            c_bug = classify_request("Fix crash and regression in password reset", all_wfs)
            self.assertEqual(c_bug["workflow_id"], "bugfix")

            c_feat = classify_request("Build new checkout feature and UX prototype", all_wfs)
            self.assertEqual(c_feat["workflow_id"], "feature")

            c_res = classify_request("Run thesis experiment and benchmark chapter 4", all_wfs)
            self.assertEqual(c_res["workflow_id"], "hybrid-research")

            c_fallback = classify_request("zzz qqq", all_wfs, default_workflow_id="feature")
            self.assertEqual(c_fallback["workflow_id"], "feature")
            self.assertEqual(c_fallback["confidence"], "fallback")

            # Build stage guide for bugfix item
            item = store.start_item("bugfix", "Fix token expiry", item_id="B09")
            guide = build_stage_guide(
                item,
                wf_store.require_workflow("bugfix"),
                layout.template_vars(),
                approval_mode="cli_only",
            )
            self.assertEqual(guide["item_id"], "B09")
            self.assertEqual(guide["stage"]["id"], "investigate")
            self.assertEqual(guide["stage"]["actor"], "orchestrator")
            self.assertIsNotNone(guide["scope_guard"])
            self.assertTrue(any("reclassify B09 --to feature" in line for line in guide["scope_guard"]["checklist"]))
            self.assertEqual(guide["next_command"], "agent-harness item advance B09")
            self.assertEqual(
                guide["gates"][0]["resolved_artifact"]["path_or_target"],
                str(layout.docs_dir / "plans" / "B09.md"),
            )

    def test_reject_without_on_reject_blocks_and_reclassify_preserves_shared_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp, approval_mode="cli_only")
            wf_a = WorkflowDefinition(
                workflow_id="quick-a",
                stages=(
                    WorkflowStage(id="triage", name="Triage", next="review"),
                    WorkflowStage(
                        id="review",
                        name="Review",
                        actor="human",
                        gates=(
                            WorkflowGate(type="artifact_exists", uri="url://https://example.com/spec"),
                            WorkflowGate(type="human_approval", prompt="Approve URL spec?"),
                        ),
                        next="done",
                    ),
                ),
            )
            wf_b = WorkflowDefinition(
                workflow_id="full-b",
                stages=(
                    WorkflowStage(id="triage", name="Triage", next="design"),
                    WorkflowStage(id="design", name="Design", next="review"),
                    WorkflowStage(id="review", name="Review", next="done"),
                ),
            )
            wf_store.add_workflow(wf_a)
            wf_store.add_workflow(wf_b)

            store.start_item("quick-a", "Shared stage item", item_id="S01")
            self.assertTrue(store.advance_item("S01").advanced)
            self.assertEqual(store.require_item("S01").current_stage, "review")

            # Guide should recommend CLI approval command under cli_only
            g_review = build_stage_guide(
                store.require_item("S01"),
                wf_store.require_workflow("quick-a"),
                layout.template_vars(),
                approval_mode="cli_only",
            )
            self.assertEqual(g_review["next_command"], "agent-harness item approve S01 --via cli")

            # Reject without on_reject -> marks blocked
            rej = store.reject_item("S01", reason="Missing details")
            self.assertFalse(rej.advanced)
            self.assertEqual(rej.item.status, "blocked")
            self.assertEqual(rej.item.stage_statuses["review"], "blocked")

            # Reclassify quick-a -> full-b: shared `triage` stays done, `design` becomes active!
            reclass = store.reclassify_item("S01", "full-b", reason="Needs formal design stage")
            self.assertEqual(reclass.item.current_stage, "design")
            self.assertEqual(reclass.item.stage_statuses["triage"], "done")
            self.assertEqual(reclass.item.stage_statuses["design"], "active")
            self.assertEqual(reclass.item.status, "active")

    def test_migrate_include_earlier_run_and_edit_delivery_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, layout, wf_store, store = self._setup_env(tmp)
            plans = layout.docs_dir / "plans"
            plans.mkdir(parents=True)
            (plans / "E01.md").write_text("# Plan\n", encoding="utf-8")

            store.start_item("bugfix", "Earlier stage rewind", item_id="E01")
            self.assertTrue(store.advance_item("E01").advanced)
            self.assertEqual(store.require_item("E01").current_stage, "implement")

            wf_v2 = wf_store.edit_workflow(
                "bugfix",
                add_stage=WorkflowStage(id="arch_check", name="Architecture Check", actor="orchestrator"),
                before_stage="implement",
                set_delivery={"strategy": "local-merge", "merge_owner": "harness"},
                set_verification={"mode": "hybrid", "workflows": ["ci.yml"]},
            )
            self.assertEqual(wf_v2.version, 2)
            self.assertEqual(wf_v2.get_stage("deliver_pr").delivery["strategy"], "local-merge")
            self.assertEqual(wf_v2.get_stage("deliver_pr").verification["mode"], "hybrid")

            report = store.migrate_items_to_version(
                "bugfix",
                2,
                policy="migrate",
                include_earlier="run",
            )
            self.assertEqual(report["migrated"], ["E01"])
            e01 = store.require_item("E01")
            self.assertEqual(e01.current_stage, "arch_check")
            self.assertEqual(e01.stage_statuses["arch_check"], "active")
            self.assertEqual(e01.stage_statuses["implement"], "pending")


if __name__ == "__main__":
    unittest.main()
