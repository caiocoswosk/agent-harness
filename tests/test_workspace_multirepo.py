"""
Comprehensive tests for the Multi-Repo Workspace Engine (`core/workspace.py`).

All tests run strictly isolated inside temporary directories with explicit
`xdg_config_home` / `xdg_data_home` overrides so the real user `$HOME` is
never read or mutated.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

from agent_harness.core.layout import default_config_for_profile, git_common_dir_for
from agent_harness.core.ports import TaskSpec, TaskStatus, VerificationReceipt
from agent_harness.core.workspace import (
    CrossRepoRef,
    DriftFinding,
    InvalidCrossRepoRefError,
    ResolvedCrossRepoRef,
    WorkspaceConfig,
    WorkspaceError,
    WorkspaceRepo,
    attach_repo,
    build_coordinated_pr_links,
    create_workspace,
    detect_cross_repo_drift,
    discover_workspace,
    list_workspaces,
    load_workspace,
    parse_cross_repo_ref,
    repo_owned_sets_overlap,
    resolve_cross_repo_ref,
    workspace_audit,
    workspace_status,
    workspaces_registry_path,
)


def _git(cwd: pathlib.Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout.strip()


def _init_git_repo(
    repo_dir: pathlib.Path,
    *,
    files: dict[str, str] | None = None,
    branch: str = "main",
) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", branch)
    _git(repo_dir, "config", "user.email", "worker@example.test")
    _git(repo_dir, "config", "user.name", "Test Worker")
    initial_files = files if files is not None else {"README.md": f"# {repo_dir.name}\n"}
    for rel_path, content in initial_files.items():
        full = repo_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "Initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def _commit_file(repo_dir: pathlib.Path, rel_path: str, content: str, message: str) -> str:
    full = repo_dir / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", rel_path)
    _git(repo_dir, "commit", "-m", message)
    return _git(repo_dir, "rev-parse", "HEAD")


class TestWorkspaceMultirepo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name).resolve()
        self.xdg_config = self.root / "xdg-config"
        self.xdg_data = self.root / "xdg-data"
        self.xdg_config.mkdir()
        self.xdg_data.mkdir()

    def tearDown(self) -> None:
        # Ensure any read-only materialized snapshots can be cleaned up cleanly.
        for path in self.root.rglob("*"):
            try:
                if path.is_file() and not os.access(path, os.W_OK):
                    path.chmod(0o644)
            except OSError:
                pass
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Parent-Folder Workspace (Zero Extra Git Repo)
    # ------------------------------------------------------------------

    def test_parent_folder_workspace_zero_git_and_discovery(self) -> None:
        parent = self.root / "my-platform"
        parent.mkdir()
        payments = parent / "payments-service"
        bff = parent / "bff-api"
        web = parent / "web-frontend"

        _init_git_repo(payments, files={"openapi.yaml": "openapi: 3.1.0\n"})
        _init_git_repo(bff, files={"src/index.ts": "export const bff = 1;\n"})
        _init_git_repo(web, files={"src/index.ts": "export const web = 1;\n"})

        # Give payments and bff distinct harness storage profiles.
        (payments / ".harness").mkdir()
        (payments / ".harness" / "config.json").write_text(
            json.dumps(default_config_for_profile(payments, "in-repo-tracked")),
            encoding="utf-8",
        )
        (bff / ".harness").mkdir()
        (bff / ".harness" / "config.json").write_text(
            json.dumps(default_config_for_profile(bff, "in-repo-untracked")),
            encoding="utf-8",
        )

        ws = create_workspace(
            "my-platform",
            workspace_dir=parent,
            repos={"payments-service": payments, "bff-api": bff},
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )
        ws = attach_repo(
            ws,
            "web-frontend",
            web,
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )

        # Invariant: ZERO `.git` created in workspace root!
        self.assertFalse((parent / ".git").exists())
        self.assertIsNone(git_common_dir_for(parent))
        self.assertEqual(ws.mode, "parent-folder")
        self.assertFalse(ws.is_virtual)
        self.assertEqual(ws.config_path, (parent / ".harness" / "workspace.json").resolve())
        self.assertTrue(ws.config_path.is_file())
        self.assertEqual(ws.repo_aliases, ("bff-api", "payments-service", "web-frontend"))
        self.assertEqual(ws.repos["payments-service"].storage_profile, "in-repo-tracked")
        self.assertEqual(ws.repos["bff-api"].storage_profile, "in-repo-untracked")
        self.assertEqual(ws.repos["web-frontend"].storage_profile, "unconfigured")

        # Load by directory path and by file path.
        loaded_dir = load_workspace(parent)
        loaded_file = load_workspace(ws.config_path)
        self.assertEqual(loaded_dir.name, "my-platform")
        self.assertEqual(loaded_file.repo_aliases, ws.repo_aliases)

        # Discover from parent dir, sibling repo root, and nested subdir.
        nested = web / "src" / "components"
        nested.mkdir(parents=True)
        for probe in (parent, payments, nested):
            discovered = discover_workspace(
                probe,
                xdg_config_home=self.xdg_config,
                xdg_data_home=self.xdg_data,
            )
            self.assertIsNotNone(discovered)
            assert discovered is not None
            self.assertEqual(discovered.name, "my-platform")
            self.assertEqual(discovered.config_path, ws.config_path)

    def test_parent_folder_rejects_git_repo_as_workspace_root(self) -> None:
        git_dir = self.root / "already-a-repo"
        _init_git_repo(git_dir)
        with self.assertRaises(WorkspaceError) as ctx:
            create_workspace("bad-ws", workspace_dir=git_dir)
        self.assertEqual(ctx.exception.code, "WORKSPACE_IS_GIT_REPO")

    def test_parent_folder_without_xdg_does_not_mutate_registry(self) -> None:
        parent = self.root / "isolated-parent"
        parent.mkdir()
        svc = parent / "svc"
        _init_git_repo(svc)
        clean_env: dict[str, str] = {}
        ws = create_workspace(
            "isolated-parent",
            workspace_dir=parent,
            repos={"svc": svc},
            env=clean_env,
        )
        self.assertTrue((parent / ".harness" / "workspace.json").is_file())
        self.assertFalse((parent / ".git").exists())
        self.assertFalse(workspaces_registry_path(self.xdg_config).exists())
        self.assertEqual(ws.name, "isolated-parent")

    # ------------------------------------------------------------------
    # 2. Virtual Workspace (Scattered Repos, Zero Extra Git Repo)
    # ------------------------------------------------------------------

    def test_virtual_workspace_scattered_repos_zero_git_and_discovery(self) -> None:
        repo_a = self.root / "zone-a" / "payments"
        repo_b = self.root / "zone-b" / "nested" / "bff"
        repo_c = self.root / "zone-c" / "web"
        _init_git_repo(repo_a)
        _init_git_repo(repo_b)
        _init_git_repo(repo_c)

        ws = create_workspace(
            "checkout-platform",
            virtual=True,
            repos={"payments": repo_a, "bff": repo_b},
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )
        ws = attach_repo(
            ws,
            "web",
            repo_c,
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )

        expected_cfg = self.xdg_data / "agent-harness" / "workspaces" / "checkout-platform" / "workspace.json"
        self.assertTrue(ws.is_virtual)
        self.assertEqual(ws.mode, "virtual")
        self.assertEqual(ws.config_path, expected_cfg.resolve())
        self.assertTrue(expected_cfg.is_file())

        # Invariant: ZERO `.git` created in virtual workspace root or XDG dirs!
        self.assertFalse((ws.workspace_root / ".git").exists())
        self.assertIsNone(git_common_dir_for(ws.workspace_root))
        self.assertEqual(list(self.xdg_data.rglob(".git")), [])
        self.assertEqual(list(self.xdg_config.rglob(".git")), [])

        # Indexed in `<xdg_config>/agent-harness/workspaces.json`.
        reg_path = workspaces_registry_path(self.xdg_config)
        self.assertTrue(reg_path.is_file())
        indexed = list_workspaces(xdg_config_home=self.xdg_config)
        self.assertEqual(len(indexed), 1)
        self.assertEqual(indexed[0]["name"], "checkout-platform")
        self.assertEqual(indexed[0]["mode"], "virtual")
        self.assertEqual(set(indexed[0]["repos"].keys()), {"payments", "bff", "web"})

        # Load by name via registry.
        loaded = load_workspace(
            "checkout-platform",
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )
        self.assertEqual(loaded.repo_aliases, ("bff", "payments", "web"))

        # Discover from inside any scattered repo or nested subdir.
        sub_b = repo_b / "src" / "handlers"
        sub_b.mkdir(parents=True)
        for probe in (repo_a, sub_b, repo_c, ws.workspace_root):
            found = discover_workspace(
                probe,
                xdg_config_home=self.xdg_config,
                xdg_data_home=self.xdg_data,
            )
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.name, "checkout-platform")

        # Unrelated directory outside any workspace returns None.
        unrelated = self.root / "unrelated-dir"
        unrelated.mkdir()
        self.assertIsNone(
            discover_workspace(
                unrelated,
                xdg_config_home=self.xdg_config,
                xdg_data_home=self.xdg_data,
            )
        )

    def test_attach_repo_rejects_non_git_directory(self) -> None:
        parent = self.root / "ws-non-git"
        parent.mkdir()
        not_git = parent / "plain-folder"
        not_git.mkdir()
        ws = create_workspace("ws-non-git", workspace_dir=parent)
        with self.assertRaises(WorkspaceError) as ctx:
            attach_repo(ws, "plain", not_git)
        self.assertEqual(ctx.exception.code, "NOT_A_GIT_REPO")

    # ------------------------------------------------------------------
    # 3. Repo-Scoped Ownership (`repo_owned_sets_overlap`)
    # ------------------------------------------------------------------

    def test_repo_scoped_ownership_non_collision_and_same_repo_overlap(self) -> None:
        # Identical paths in different repos NEVER conflict.
        self.assertEqual(
            repo_owned_sets_overlap("bff-api", ["src/index.ts", "src/**"], "web-frontend", ["src/index.ts", "src/**"]),
            [],
        )
        # Empty/default repo vs explicitly named repo do not collide.
        self.assertEqual(
            repo_owned_sets_overlap("", ["src/app.py"], "bff-api", ["src/app.py"]),
            [],
        )
        # Same repo delegates to exact glob overlap.
        conflicts = repo_owned_sets_overlap(
            "bff-api",
            ["src/*.ts"],
            "bff-api",
            ["src/checkout.*"],
        )
        self.assertEqual(conflicts, [("src/*.ts", "src/checkout.*")])

        # Same repo with disjoint paths does not conflict.
        self.assertEqual(
            repo_owned_sets_overlap("bff-api", ["src/routes/*.ts"], "bff-api", ["src/models/*.ts"]),
            [],
        )

        # Both empty/default (single-repo compatibility) delegates to exact glob overlap.
        default_conflicts = repo_owned_sets_overlap(
            None,
            ["src/core/**"],
            "",
            ["src/core/workspace.py"],
        )
        self.assertEqual(default_conflicts, [("src/core/**", "src/core/workspace.py")])

    # ------------------------------------------------------------------
    # 4. Strictly Versioned Cross-Repo References (`<repo>@<ref>:<path>`)
    # ------------------------------------------------------------------

    def test_parse_cross_repo_ref_strict_validation(self) -> None:
        ref = parse_cross_repo_ref("bff-api@task/t02:src/routes/checkout.ts")
        self.assertEqual(ref.repo, "bff-api")
        self.assertEqual(ref.ref, "task/t02")
        self.assertEqual(ref.path, "src/routes/checkout.ts")
        self.assertTrue(ref.is_task_ref)
        self.assertEqual(ref.task_id, "t02")
        self.assertEqual(ref.raw, "bff-api@task/t02:src/routes/checkout.ts")

        tag_ref = parse_cross_repo_ref("payments-service@v2.4.0:./openapi.yaml")
        self.assertEqual(tag_ref.path, "openapi.yaml")
        self.assertFalse(tag_ref.is_task_ref)
        self.assertIsNone(tag_ref.task_id)

        # Reject unversioned refs and malformed inputs.
        invalid_refs = [
            "",
            "bff-api:src/routes/checkout.ts",  # missing @<ref>
            "../bff-api/src/routes/checkout.ts",  # raw filesystem path
            "bff-api@main",  # missing :path
            "bff-api@main:",  # empty path
            "@main:openapi.yaml",  # empty repo
            "bff-api@:openapi.yaml",  # empty ref
            "bff-api@main:/etc/passwd",  # absolute path
            "bff-api@main:../secret.txt",  # path traversal
            "bff-api@main branch:openapi.yaml",  # whitespace in ref
        ]
        for raw in invalid_refs:
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidCrossRepoRefError) as ctx:
                    parse_cross_repo_ref(raw)
                self.assertIsInstance(ctx.exception, ValueError)
                self.assertIsInstance(ctx.exception, WorkspaceError)

    def test_resolve_cross_repo_ref_immune_to_checked_out_branch_and_dirty_tree(self) -> None:
        parent = self.root / "ws-refs"
        parent.mkdir()
        bff = parent / "bff-api"
        main_sha = _init_git_repo(
            bff,
            files={"src/routes/checkout.ts": "export const version = 'main-v1';\n"},
            branch="main",
        )
        _git(bff, "tag", "v1.0.0")

        # Switch target repo to a completely different branch and add dirty uncommitted edits!
        _git(bff, "checkout", "-b", "feature/wip-experiment")
        _commit_file(
            bff,
            "src/routes/checkout.ts",
            "export const version = 'wip-branch';\n",
            "WIP branch change",
        )
        (bff / "src/routes/checkout.ts").write_text(
            "export const version = 'dirty-working-tree';\n",
            encoding="utf-8",
        )

        ws = create_workspace("ws-refs", workspace_dir=parent, repos={"bff-api": bff})

        # Resolving bff-api@main reads exact committed content from `main`, ignoring wip branch & dirty edits!
        state_dir = self.root / "custom-state"
        resolved = resolve_cross_repo_ref(
            ws,
            "bff-api@main:src/routes/checkout.ts",
            state_dir=state_dir,
            materialize=True,
        )
        self.assertEqual(resolved.resolved_sha, main_sha)
        self.assertEqual(resolved.resolved_from, "git-ref")
        self.assertEqual(resolved.checked_out_branch, "feature/wip-experiment")
        self.assertEqual(resolved.content, "export const version = 'main-v1';\n")
        self.assertFalse(resolved.behind_origin)
        self.assertIsNotNone(resolved.snapshot_path)
        assert resolved.snapshot_path is not None
        self.assertTrue(resolved.snapshot_path.is_file())
        self.assertIn("cross-refs", resolved.snapshot_path.parts)
        self.assertEqual(resolved.snapshot_path.read_text(encoding="utf-8"), resolved.content)
        # Snapshot must be read-only (no write bits set).
        mode = stat.S_IMODE(resolved.snapshot_path.stat().st_mode)
        self.assertEqual(mode & 0o222, 0)

        # Resolve by tag and by short SHA.
        by_tag = resolve_cross_repo_ref(ws, "bff-api@v1.0.0:src/routes/checkout.ts")
        self.assertEqual(by_tag.resolved_sha, main_sha)
        by_sha = resolve_cross_repo_ref(ws, f"bff-api@{main_sha[:10]}:src/routes/checkout.ts")
        self.assertEqual(by_sha.resolved_sha, main_sha)
        self.assertEqual(by_sha.resolved_from, "commit-sha")

    def test_resolve_task_ref_uses_verified_receipt_head_sha(self) -> None:
        parent = self.root / "ws-receipt"
        parent.mkdir()
        bff = parent / "bff-api"
        _init_git_repo(bff, files={"openapi.yaml": "version: 0\n"}, branch="main")
        _git(bff, "checkout", "-b", "task/t02")
        verified_sha = _commit_file(bff, "openapi.yaml", "version: 1-verified\n", "Verified Pix contract")
        # Add an extra unverified commit on task/t02 and check out main.
        _commit_file(bff, "openapi.yaml", "version: 2-unverified\n", "Unverified WIP commit")
        _git(bff, "checkout", "main")

        ws = create_workspace("ws-receipt", workspace_dir=parent, repos={"bff-api": bff})

        # 1. Explicit receipt_lookup returning a VerificationReceipt takes precedence over branch tip.
        receipt = VerificationReceipt(
            task_id="T02",
            agent_id="worker-1",
            attempt=1,
            verified_at="2026-01-01T00:00:00Z",
            head_sha=verified_sha,
            tree_sha="0" * 40,
            passed=True,
        )
        res_explicit = resolve_cross_repo_ref(
            ws,
            "bff-api@task/t02:openapi.yaml",
            receipt_lookup=lambda repo, task_id: receipt if (repo == "bff-api" and task_id.lower() == "t02") else None,
        )
        self.assertEqual(res_explicit.resolved_sha, verified_sha)
        self.assertEqual(res_explicit.resolved_from, "receipt")
        self.assertEqual(res_explicit.content, "version: 1-verified\n")

        # 2. Automatic on-disk receipt discovery under `<git-common-dir>/harness/receipts/`.
        common = git_common_dir_for(bff)
        assert common is not None
        receipts_dir = common / "harness" / "receipts"
        receipts_dir.mkdir(parents=True, exist_ok=True)
        (receipts_dir / "T02-attempt-1.json").write_text(
            json.dumps(receipt.to_dict()),
            encoding="utf-8",
        )
        res_auto = resolve_cross_repo_ref(ws, "bff-api@task/t02:openapi.yaml")
        self.assertEqual(res_auto.resolved_sha, verified_sha)
        self.assertEqual(res_auto.resolved_from, "receipt")
        self.assertEqual(res_auto.content, "version: 1-verified\n")

    def test_resolve_cross_repo_ref_detects_behind_origin(self) -> None:
        bare_remote = self.root / "origin-payments.git"
        _git(self.root, "init", "--bare", "-b", "main", str(bare_remote))

        parent = self.root / "ws-origin"
        parent.mkdir()
        payments = parent / "payments-service"
        local_sha = _init_git_repo(payments, files={"openapi.yaml": "v1\n"}, branch="main")
        _git(payments, "remote", "add", "origin", str(bare_remote))
        _git(payments, "push", "-u", "origin", "main")

        # Another clone pushes a newer commit to origin/main.
        other_clone = self.root / "other-clone"
        _git(self.root, "clone", str(bare_remote), str(other_clone))
        _git(other_clone, "config", "user.email", "teammate@example.test")
        _git(other_clone, "config", "user.name", "Teammate")
        remote_sha = _commit_file(other_clone, "openapi.yaml", "v2-remote\n", "Remote contract update")
        _git(other_clone, "push", "origin", "main")

        # Fetch in attached repo WITHOUT pulling/fast-forwarding local `main`.
        _git(payments, "fetch", "origin")

        ws = create_workspace("ws-origin", workspace_dir=parent, repos={"payments-service": payments})
        resolved = resolve_cross_repo_ref(ws, "payments-service@main:openapi.yaml")
        self.assertEqual(resolved.resolved_sha, local_sha)
        self.assertTrue(resolved.behind_origin)
        self.assertEqual(resolved.behind_count, 1)
        self.assertEqual(resolved.origin_sha, remote_sha)
        self.assertEqual(len(resolved.warnings), 1)
        self.assertIn("behind origin/main by 1 commit", resolved.warnings[0])

    # ------------------------------------------------------------------
    # 5. Cross-Repo Drift Detection (`CROSS_REPO_REF_DRIFT`)
    # ------------------------------------------------------------------

    def test_detect_cross_repo_drift(self) -> None:
        parent = self.root / "ws-drift"
        parent.mkdir()
        bff = parent / "bff-api"
        sha_v1 = _init_git_repo(bff, files={"openapi.yaml": "v1\n"}, branch="main")
        ws = create_workspace("ws-drift", workspace_dir=parent, repos={"bff-api": bff})

        recorded = resolve_cross_repo_ref(ws, "bff-api@main:openapi.yaml")
        # Before any new commits: zero drift.
        self.assertEqual(detect_cross_repo_drift(ws, [recorded]), [])
        self.assertEqual(detect_cross_repo_drift(ws, [recorded.to_dict()]), [])

        # Advance bff-api@main to a new commit.
        sha_v2 = _commit_file(bff, "openapi.yaml", "v2\n", "Breaking contract change")
        findings = detect_cross_repo_drift(ws, [recorded])
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertIsInstance(finding, DriftFinding)
        self.assertEqual(finding.code, "CROSS_REPO_REF_DRIFT")
        self.assertEqual(finding.severity, "error")
        self.assertEqual(finding.repo, "bff-api")
        self.assertEqual(finding.ref, "main")
        self.assertEqual(finding.path, "openapi.yaml")
        self.assertEqual(finding.recorded_sha, sha_v1)
        self.assertEqual(finding.current_sha, sha_v2)

        # Also detects drift when a referenced file is removed from the ref.
        _git(bff, "rm", "openapi.yaml")
        _git(bff, "commit", "-m", "Remove openapi.yaml")
        removed_findings = detect_cross_repo_drift(ws, [recorded])
        self.assertEqual(len(removed_findings), 1)
        self.assertEqual(removed_findings[0].code, "CROSS_REPO_REF_DRIFT")
        self.assertEqual(removed_findings[0].current_sha, "")

    def test_detect_drift_when_task_receipt_advances_and_worktree_discovery(self) -> None:
        repo_a = self.root / "scattered" / "api"
        _init_git_repo(repo_a, files={"contract.json": '{"v": 1}\n'}, branch="main")
        _git(repo_a, "checkout", "-b", "task/t10")
        sha_attempt1 = _commit_file(repo_a, "contract.json", '{"v": 2}\n', "Attempt 1")
        sha_attempt2 = _commit_file(repo_a, "contract.json", '{"v": 3}\n', "Attempt 2")
        _git(repo_a, "checkout", "main")

        # Linked worktree located completely outside `repo_a`.
        linked_wt = self.root / "external-wt" / "T10"
        _git(repo_a, "worktree", "add", str(linked_wt), "task/t10")

        ws = create_workspace(
            "receipt-drift-ws",
            virtual=True,
            repos={"api": repo_a},
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )

        # Discover virtual workspace from inside the external linked worktree!
        found = discover_workspace(
            linked_wt,
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.name, "receipt-drift-ws")

        common = git_common_dir_for(repo_a)
        assert common is not None
        receipts_dir = common / "harness" / "receipts"
        receipts_dir.mkdir(parents=True, exist_ok=True)
        (receipts_dir / "T10-attempt-1.json").write_text(
            json.dumps(
                VerificationReceipt(
                    task_id="T10",
                    agent_id="worker-a",
                    attempt=1,
                    verified_at="2026-01-01T00:00:00Z",
                    head_sha=sha_attempt1,
                    tree_sha="0" * 40,
                    passed=True,
                ).to_dict()
            ),
            encoding="utf-8",
        )

        resolved_v1 = resolve_cross_repo_ref(ws, "api@task/t10:contract.json")
        self.assertEqual(resolved_v1.resolved_sha, sha_attempt1)
        self.assertEqual(resolved_v1.content, '{"v": 2}\n')
        self.assertEqual(detect_cross_repo_drift(ws, [resolved_v1]), [])

        # New verified attempt 2 lands -> drift detected automatically!
        (receipts_dir / "T10-attempt-2.json").write_text(
            json.dumps(
                VerificationReceipt(
                    task_id="T10",
                    agent_id="worker-a",
                    attempt=2,
                    verified_at="2026-01-01T01:00:00Z",
                    head_sha=sha_attempt2,
                    tree_sha="0" * 40,
                    passed=True,
                ).to_dict()
            ),
            encoding="utf-8",
        )
        drift = detect_cross_repo_drift(ws, [resolved_v1])
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0].code, "CROSS_REPO_REF_DRIFT")
        self.assertEqual(drift[0].recorded_sha, sha_attempt1)
        self.assertEqual(drift[0].current_sha, sha_attempt2)

        # Error cases: unknown repo, unknown ref, unknown path.
        with self.assertRaises(WorkspaceError) as unknown_repo:
            resolve_cross_repo_ref(ws, "ghost@main:contract.json")
        self.assertEqual(unknown_repo.exception.code, "REPO_NOT_FOUND")

        with self.assertRaises(WorkspaceError) as unknown_ref:
            resolve_cross_repo_ref(ws, "api@no-such-branch:contract.json")
        self.assertEqual(unknown_ref.exception.code, "REF_NOT_FOUND")

        with self.assertRaises(WorkspaceError) as unknown_path:
            resolve_cross_repo_ref(ws, "api@main:missing.json")
        self.assertEqual(unknown_path.exception.code, "PATH_NOT_FOUND_AT_REF")

    # ------------------------------------------------------------------
    # 6. Coordinated PR Cross-Links & Topological Merge Order
    # ------------------------------------------------------------------

    def test_coordinated_pr_links_standard_and_stealth(self) -> None:
        tasks = [
            # Intentionally scrambled order; mix of TaskSpec and dicts.
            {
                "id": "T04",
                "title": "Render Pix option in checkout UI",
                "repo": "web-frontend",
                "depends_on": ["T02", "T03"],
                "pr_number": 88,
                "pr_url": "https://github.com/acme/web-frontend/pull/88",
            },
            TaskSpec(
                id="T02",
                title="Expose Pix endpoint in BFF",
                repo="bff-api",
                depends_on=("T01",),
                pr_number=54,
                pr_url="https://github.com/acme/bff-api/pull/54",
                status=TaskStatus.PR_OPEN,
            ),
            {
                "id": "T03",
                "title": "Track Pix checkout funnel events",
                "repo": "analytics-service",
                "depends_on": ["T01"],
                "pr_number": 19,
                "pr_url": "https://github.com/acme/analytics-service/pull/19",
            },
            TaskSpec(
                id="T01",
                title="Add Pix payment intent domain & API",
                repo="payments-service",
                depends_on=(),
                pr_number=101,
                pr_url="https://github.com/acme/payments-service/pull/101",
                status=TaskStatus.PR_OPEN,
            ),
        ]

        standard = build_coordinated_pr_links(tasks, stealth=False)
        self.assertFalse(standard["stealth"])
        self.assertEqual(standard["merge_order"], ["T01", "T02", "T03", "T04"])
        self.assertEqual(standard["merge_waves"], [["T01"], ["T02", "T03"], ["T04"]])
        self.assertEqual(set(standard["pr_blocks"].keys()), {"T01", "T02", "T03", "T04"})

        t02_block = standard["pr_blocks"]["T02"]
        self.assertIn("Agent Harness", t02_block)
        self.assertIn("[#54](https://github.com/acme/bff-api/pull/54) **(this PR)**", t02_block)
        self.assertIn("[#101](https://github.com/acme/payments-service/pull/101)", t02_block)
        self.assertIn("`payments-service` (#101) -> `bff-api` (#54) + `analytics-service` (#19) -> `web-frontend` (#88)", t02_block)

        # Stealth mode: ZERO harness branding anywhere!
        stealth = build_coordinated_pr_links(tasks, stealth=True)
        self.assertTrue(stealth["stealth"])
        self.assertEqual(stealth["merge_order"], ["T01", "T02", "T03", "T04"])
        for tid, block in stealth["pr_blocks"].items():
            self.assertNotIn("harness", block.lower(), f"Stealth PR block for {tid} leaked harness branding")
            self.assertIn("### Related Pull Requests", block)
            self.assertIn("**(this PR)**", block)
            self.assertIn("Recommended merge order:", block)
        self.assertNotIn("harness", stealth["summary_markdown"].lower())

    def test_coordinated_pr_links_rejects_dependency_cycle(self) -> None:
        cyclic = [
            {"id": "T01", "repo": "svc-a", "depends_on": ["T02"], "pr_number": 1},
            {"id": "T02", "repo": "svc-b", "depends_on": ["T01"], "pr_number": 2},
        ]
        with self.assertRaises(WorkspaceError) as ctx:
            build_coordinated_pr_links(cyclic)
        self.assertEqual(ctx.exception.code, "DEPENDENCY_CYCLE")

    # ------------------------------------------------------------------
    # 7. Workspace Status & Consolidated Audit
    # ------------------------------------------------------------------

    def test_workspace_status_and_audit(self) -> None:
        parent = self.root / "ws-audit"
        parent.mkdir()
        svc_a = parent / "svc-a"
        svc_b = parent / "svc-b"
        sha_a = _init_git_repo(svc_a, files={"api.yaml": "v1\n"})
        sha_b = _init_git_repo(svc_b, files={"ui.tsx": "export {};\n"})

        (svc_a / ".harness").mkdir()
        (svc_a / ".harness" / "config.json").write_text(
            json.dumps(default_config_for_profile(svc_a, "in-repo-tracked")),
            encoding="utf-8",
        )
        _git(svc_a, "add", ".harness/config.json")
        _git(svc_a, "commit", "-m", "Add harness config")
        sha_a = _git(svc_a, "rev-parse", "HEAD")

        ws = create_workspace(
            "ws-audit",
            workspace_dir=parent,
            repos={"svc-a": svc_a, "svc-b": svc_b},
            xdg_config_home=self.xdg_config,
            xdg_data_home=self.xdg_data,
        )

        status = workspace_status(ws, xdg_config_home=self.xdg_config, xdg_data_home=self.xdg_data)
        self.assertEqual(status["repo_count"], 2)
        self.assertEqual(status["clean_repos"], 2)
        self.assertEqual(status["dirty_repos"], 0)
        self.assertEqual(status["missing_repos"], 0)
        self.assertEqual(status["repos"]["svc-a"]["head_sha"], sha_a)
        self.assertEqual(status["repos"]["svc-a"]["branch"], "main")
        self.assertEqual(status["repos"]["svc-a"]["storage_profile"], "in-repo-tracked")
        self.assertEqual(status["repos"]["svc-b"]["head_sha"], sha_b)
        self.assertTrue(status["repos"]["svc-b"]["clean"])

        recorded = resolve_cross_repo_ref(ws, "svc-a@main:api.yaml")
        audit_ok = workspace_audit(ws, recorded_refs=[recorded])
        self.assertTrue(audit_ok["ok"])
        self.assertFalse(audit_ok["workspace_root_is_git_repo"])
        self.assertEqual(audit_ok["errors_count"], 0)
        self.assertEqual(audit_ok["drift_count"], 0)

        # Make svc-b dirty, advance svc-a to trigger drift, and delete svc-b later.
        (svc_b / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        _commit_file(svc_a, "api.yaml", "v2\n", "Advance contract")
        audit_drift = workspace_audit(ws, recorded_refs=[recorded])
        self.assertFalse(audit_drift["ok"])
        codes = {f["code"] for f in audit_drift["findings"]}
        self.assertIn("REPO_DIRTY", codes)
        self.assertIn("CROSS_REPO_REF_DRIFT", codes)
        self.assertEqual(audit_drift["drift_count"], 1)

        # Remove svc-b and initialize a forbidden control-plane .git in workspace root.
        shutil.rmtree(svc_b)
        _git(parent, "init", "-b", "main")
        audit_bad = workspace_audit(ws)
        self.assertFalse(audit_bad["ok"])
        self.assertTrue(audit_bad["workspace_root_is_git_repo"])
        bad_codes = {f["code"] for f in audit_bad["findings"]}
        self.assertIn("WORKSPACE_ROOT_IS_GIT_REPO", bad_codes)
        self.assertIn("REPO_MISSING", bad_codes)

    # ------------------------------------------------------------------
    # 8. Frozen Dataclass Immutability & Roundtrips
    # ------------------------------------------------------------------

    def test_frozen_dataclasses_and_serialization(self) -> None:
        repo = WorkspaceRepo(alias="api", path=self.root / "api", default_branch="main")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            repo.alias = "other"  # type: ignore[misc]
        self.assertEqual(WorkspaceRepo.from_dict(repo.to_dict()), repo)

        cfg = WorkspaceConfig(
            name="demo",
            mode="virtual",
            workspace_root=self.root / "ws",
            config_path=self.root / "ws" / "workspace.json",
            docs_dir=self.root / "ws" / "docs",
            repos={"api": repo},
        )
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cfg.name = "mutated"  # type: ignore[misc]
        self.assertEqual(WorkspaceConfig.from_dict(cfg.to_dict()), cfg)

        ref = CrossRepoRef(repo="api", ref="main", path="openapi.yaml")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ref.ref = "dev"  # type: ignore[misc]
        self.assertEqual(CrossRepoRef.from_dict(ref.to_dict()), ref)

        resolved = ResolvedCrossRepoRef(
            ref=ref,
            repo_path=self.root / "api",
            resolved_sha="a" * 40,
            resolved_from="git-ref",
            content="openapi: 3.1.0\n",
            content_sha256="b" * 64,
        )
        with self.assertRaises(dataclasses.FrozenInstanceError):
            resolved.behind_origin = True  # type: ignore[misc]
        self.assertEqual(resolved.to_dict()["raw"], "api@main:openapi.yaml")

        drift = DriftFinding(
            code="CROSS_REPO_REF_DRIFT",
            severity="error",
            repo="api",
            ref="main",
            path="openapi.yaml",
            raw="api@main:openapi.yaml",
            recorded_sha="a" * 40,
            current_sha="c" * 40,
            message="drifted",
        )
        with self.assertRaises(dataclasses.FrozenInstanceError):
            drift.severity = "warning"  # type: ignore[misc]
        self.assertEqual(DriftFinding.from_dict(drift.to_dict()), drift)


if __name__ == "__main__":
    unittest.main()
