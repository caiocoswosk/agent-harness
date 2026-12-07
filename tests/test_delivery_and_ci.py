"""
Offline Unit & Contract Tests for Hybrid/CI Verification, Delivery Orchestration,
GitHub CLI Providers (`gh`), and `PluginRegistry` Extensions (Task V2-09).

100% deterministic and offline — all `gh` CLI and remote `git push` invocations
are mocked via injectable runners; zero network access.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Mapping, Sequence

from agent_harness.core.ci_verify import (
    CiVerificationError,
    build_ci_evidence,
    resolve_verification_config,
    validate_ci_evidence,
    verify_task_with_mode,
)
from agent_harness.core.delivery import (
    DeliveryError,
    DeliveryPolicy,
    deliver_task,
    dependency_satisfied,
    render_pr_body,
    resolve_delivery_base_branch,
    resolve_delivery_policy,
    sync_deliveries,
)
from agent_harness.core.glob_match import atomic_write_json
from agent_harness.core.ports import (
    CiCheckResult,
    CiProvider,
    DeliveryProvider,
    DeliveryResult,
    ProviderConfigError,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.core.security import (
    head_and_tree,
    receipt_signature_valid,
    run_git,
    sign_receipt,
)
from agent_harness.providers.github_delivery import (
    GitHubCiProvider,
    GitHubDeliveryProvider,
    GitHubProviderError,
    scrub_stealth_text,
)
from agent_harness.providers.registry import (
    DEFAULT_CI_URI,
    DEFAULT_DELIVERY_URI,
    ENV_CI_URI,
    ENV_DELIVERY_URI,
    PluginRegistry,
    load_ci_provider,
    load_delivery_provider,
    resolve_delivery_and_ci_uris,
)


def _completed(
    cmd: Sequence[str] | str,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(cmd) if not isinstance(cmd, str) else cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _init_temp_git_repo(root: pathlib.Path) -> tuple[str, str]:
    """Create a real local Git repo with an initial commit on `main`."""
    run_git(root, "init", "-b", "main")
    run_git(root, "config", "user.name", "Harness Test")
    run_git(root, "config", "user.email", "test@example.com")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    run_git(root, "add", "README.md")
    run_git(root, "commit", "-m", "Initial commit")
    return head_and_tree(root)


class _SpyCiProvider:
    def __init__(self, results: list[CiCheckResult]) -> None:
        self._results = list(results)
        self.calls: list[dict[str, Any]] = []

    def trigger_or_watch(
        self,
        *,
        branch: str,
        head_sha: str,
        workflows: Sequence[str] = (),
        timeout_sec: int = 600,
        poll_interval_sec: int = 10,
    ) -> list[CiCheckResult]:
        self.calls.append(
            {
                "method": "trigger_or_watch",
                "branch": branch,
                "head_sha": head_sha,
                "workflows": list(workflows),
                "timeout_sec": timeout_sec,
                "poll_interval_sec": poll_interval_sec,
            }
        )
        return list(self._results)

    def get_status(
        self,
        *,
        branch: str,
        head_sha: str,
        workflows: Sequence[str] = (),
    ) -> list[CiCheckResult]:
        self.calls.append(
            {
                "method": "get_status",
                "branch": branch,
                "head_sha": head_sha,
                "workflows": list(workflows),
            }
        )
        return list(self._results)


class _FakeBoard:
    def __init__(self, tasks: Sequence[TaskSpec]) -> None:
        self._tasks = {t.id: t for t in tasks}
        self.updates: list[tuple[str, TaskStatus, str | None]] = []

    def list_tasks(self) -> list[TaskSpec]:
        return list(self._tasks.values())

    def get_task(self, task_id: str) -> TaskSpec | None:
        return self._tasks.get(task_id)

    def save_task(self, task: TaskSpec) -> TaskSpec:
        self._tasks[task.id] = task
        return task

    def delete_task(self, task_id: str) -> bool:
        return self._tasks.pop(task_id, None) is not None

    def update_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        merge_commit: str | None = None,
    ) -> TaskSpec:
        self.updates.append((task_id, status, merge_commit))
        cur = self._tasks[task_id]
        updated = TaskSpec.from_dict({**cur.to_dict(), "status": status.value, "merge_commit": merge_commit})
        self._tasks[task_id] = updated
        return updated


class _BrokenProvider:
    def unrelated(self) -> None:
        pass


# ---------------------------------------------------------------------------
# 1. PluginRegistry Extensions (`github://` + `plugin://` + Env Precedence)
# ---------------------------------------------------------------------------


class TestRegistryDeliveryAndCi(unittest.TestCase):
    def test_builtin_github_schemes_and_instantiation(self) -> None:
        reg = PluginRegistry()
        self.assertIn("github", reg.delivery_schemes)
        self.assertIn("github", reg.ci_schemes)
        # Existing board/coordinator schemes remain intact
        self.assertIn("markdown", reg.board_schemes)
        self.assertIn("git", reg.coordinator_schemes)

        delivery = reg.create_delivery("github://acme/widgets?remote=upstream")
        self.assertIsInstance(delivery, GitHubDeliveryProvider)
        self.assertIsInstance(delivery, DeliveryProvider)
        self.assertEqual(delivery.repo, "acme/widgets")
        self.assertEqual(delivery.remote, "upstream")

        ci = reg.create_ci("github://acme/widgets?gh_bin=/usr/local/bin/gh")
        self.assertIsInstance(ci, GitHubCiProvider)
        self.assertIsInstance(ci, CiProvider)
        self.assertEqual(ci.repo, "acme/widgets")
        self.assertEqual(ci.gh_bin, "/usr/local/bin/gh")

    def test_dynamic_plugin_loading_and_protocol_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_path = pathlib.Path(tmpdir) / "ext_gitlab_providers.py"
            plugin_path.write_text(
                "\n".join(
                    [
                        "from agent_harness.core.ports import CiCheckResult, DeliveryResult",
                        "class GitLabDelivery:",
                        "    def __init__(self, target='', params=None, root=None):",
                        "        self.target = target",
                        "        self.params = params or {}",
                        "    def deliver(self, task, *, branch, base_branch='main', title='', body='', strategy='pull-request', merge_owner='human', stealth=False, dry_run=False, metadata=None):",
                        "        return DeliveryResult(strategy=strategy, task_id=task.id, branch=branch, merged=False, pr_number=7, pr_url='https://gitlab.example/mr/7', status='awaiting_review')",
                        "    def sync_status(self, task, *, branch='', pr_number=None, pr_url=''):",
                        "        return DeliveryResult(strategy='pull-request', task_id=task.id, branch=branch, merged=True, status='merged')",
                        "class GitLabCi:",
                        "    def __init__(self, target='', params=None, root=None):",
                        "        self.target = target",
                        "    def trigger_or_watch(self, *, branch, head_sha, workflows=(), timeout_sec=600, poll_interval_sec=10):",
                        "        return [CiCheckResult(provider='gitlab_ci', run_id='99', workflow_name='pipeline', conclusion='success', head_sha=head_sha, passed=True)]",
                        "    def get_status(self, *, branch, head_sha, workflows=()):",
                        "        return []",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            sys.path.insert(0, tmpdir)
            try:
                reg = PluginRegistry()
                deliv = reg.create_delivery(
                    "plugin://ext_gitlab_providers:GitLabDelivery/group/proj?token_env=GL_TOKEN",
                    root=tmpdir,
                )
                self.assertIsInstance(deliv, DeliveryProvider)
                self.assertEqual(deliv.target, "group/proj")
                self.assertEqual(deliv.params["token_env"], "GL_TOKEN")

                ci = reg.create_ci(
                    "plugin://ext_gitlab_providers:GitLabCi/group/proj",
                    root=tmpdir,
                )
                self.assertIsInstance(ci, CiProvider)
                self.assertEqual(ci.target, "group/proj")
            finally:
                sys.path.remove(tmpdir)
                sys.modules.pop("ext_gitlab_providers", None)

        reg = PluginRegistry()
        with self.assertRaises(ProviderConfigError) as d_ctx:
            reg.create_delivery(f"plugin://{__name__}:_BrokenProvider")
        self.assertIn("DeliveryProvider", str(d_ctx.exception))

        with self.assertRaises(ProviderConfigError) as c_ctx:
            reg.create_ci(f"plugin://{__name__}:_BrokenProvider")
        self.assertIn("CiProvider", str(c_ctx.exception))

        with self.assertRaises(ProviderConfigError):
            reg.register_delivery("plugin", _BrokenProvider)
        with self.assertRaises(ProviderConfigError):
            reg.register_ci("bad scheme", _BrokenProvider)

    def test_resolve_delivery_and_ci_uris_precedence_and_loaders(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            self.assertEqual(
                resolve_delivery_and_ci_uris(root=root, env={}),
                (DEFAULT_DELIVERY_URI, DEFAULT_CI_URI),
            )

            atomic_write_json(
                root / ".harness" / "local.json",
                {
                    "providers": {
                        "delivery": "github://org/from-local",
                        "ci": "github://org/ci-local",
                    }
                },
            )
            self.assertEqual(
                resolve_delivery_and_ci_uris(root=root, env={}),
                ("github://org/from-local", "github://org/ci-local"),
            )

            env = {
                ENV_DELIVERY_URI: "github://org/from-env",
                ENV_CI_URI: "github://org/ci-env",
            }
            self.assertEqual(
                resolve_delivery_and_ci_uris(root=root, env=env),
                ("github://org/from-env", "github://org/ci-env"),
            )

            deliv = load_delivery_provider(root=root, env=env)
            ci = load_ci_provider(root=root, env=env)
            self.assertIsInstance(deliv, GitHubDeliveryProvider)
            self.assertEqual(deliv.repo, "org/from-env")
            self.assertIsInstance(ci, GitHubCiProvider)
            self.assertEqual(ci.repo, "org/ci-env")


# ---------------------------------------------------------------------------
# 2. GitHubDeliveryProvider & GitHubCiProvider (`gh` Subprocess Mocked)
# ---------------------------------------------------------------------------


class TestGitHubProviders(unittest.TestCase):
    def test_delivery_creates_pr_updates_existing_and_supports_stacked_base(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            calls.append(argv)
            if argv[:3] == ["gh", "pr", "view"]:
                return _completed(argv, returncode=1, stderr="no pull requests found")
            if argv[:3] == ["gh", "pr", "create"]:
                return _completed(argv, returncode=0, stdout="https://github.com/acme/repo/pull/42\n")
            raise AssertionError(f"Unexpected command: {argv}")

        provider = GitHubDeliveryProvider(repo="acme/repo", runner=fake_runner)
        task = TaskSpec(id="T02", title="Add OAuth callback", depends_on=("T01",))

        result = provider.deliver(
            task,
            branch="task/t02",
            base_branch="task/t01",
            body="## Summary\n\nImplements OAuth callback.",
            strategy="pull-request",
            merge_owner="human",
            stealth=False,
        )
        self.assertEqual(result.pr_number, 42)
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/42")
        self.assertFalse(result.merged)
        self.assertEqual(result.status, "awaiting_review")
        self.assertTrue(result.details["stacked"])

        create_call = [c for c in calls if c[:3] == ["gh", "pr", "create"]][0]
        self.assertIn("--base", create_call)
        self.assertEqual(create_call[create_call.index("--base") + 1], "task/t01")
        self.assertIn("--repo", create_call)
        self.assertEqual(create_call[create_call.index("--repo") + 1], "acme/repo")

        # Updating an existing open PR calls `gh pr edit` instead of `gh pr create`.
        edit_calls: list[list[str]] = []

        def edit_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            edit_calls.append(argv)
            if argv[:3] == ["gh", "pr", "view"]:
                return _completed(
                    argv,
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "state": "OPEN",
                            "mergedAt": None,
                            "mergeCommit": None,
                            "url": "https://github.com/acme/repo/pull/42",
                            "number": 42,
                            "headRefOid": "a" * 40,
                        }
                    ),
                )
            if argv[:3] == ["gh", "pr", "edit"]:
                return _completed(argv, returncode=0, stdout="https://github.com/acme/repo/pull/42\n")
            raise AssertionError(f"Unexpected command: {argv}")

        provider2 = GitHubDeliveryProvider(repo="acme/repo", runner=edit_runner)
        res2 = provider2.deliver(task, branch="task/t02", base_branch="main", body="Updated body")
        self.assertEqual(res2.details["action"], "updated")
        self.assertTrue(any(c[:3] == ["gh", "pr", "edit"] for c in edit_calls))

    def test_delivery_stealth_scrubs_trailers_and_branding(self) -> None:
        captured_cmd: list[str] = []

        def fake_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            if argv[:3] == ["gh", "pr", "view"]:
                return _completed(argv, returncode=1, stderr="not found")
            if argv[:3] == ["gh", "pr", "create"]:
                captured_cmd.extend(argv)
                return _completed(argv, returncode=0, stdout="https://github.com/acme/repo/pull/99\n")
            raise AssertionError(f"Unexpected command: {argv}")

        provider = GitHubDeliveryProvider(runner=fake_runner)
        task = TaskSpec(id="T09", title="Fix billing rounding")
        dirty_body = "\n".join(
            [
                "## Summary",
                "",
                "Round currency values half-even.",
                "Generated by agent-harness v2.0",
                "<!-- agent-harness:meta -->",
                "---",
                "Harness-Task: T09",
                "Harness-Capability: L3",
                "Harness-Verified-Tree: deadbeef",
                "Harness-Receipt-HMAC: 123456",
            ]
        )

        res = provider.deliver(
            task,
            branch="task/t09",
            base_branch="main",
            title="[agent-harness] Fix billing rounding",
            body=dirty_body,
            stealth=True,
        )
        sent_title = captured_cmd[captured_cmd.index("--title") + 1]
        sent_body = captured_cmd[captured_cmd.index("--body") + 1]

        self.assertEqual(sent_title, "Fix billing rounding")
        self.assertNotIn("Harness-", sent_body)
        self.assertNotIn("agent-harness", sent_body.lower())
        self.assertNotIn("agent-harness", sent_title.lower())
        self.assertIn("Round currency values half-even.", sent_body)
        self.assertTrue(res.details["stealth"])

    def test_sync_status_normalizes_all_github_states(self) -> None:
        scenarios = [
            (
                {"state": "OPEN", "mergedAt": None, "mergeCommit": None, "url": "https://gh/pull/1", "number": 1, "headRefOid": "1" * 40, "isDraft": True},
                "pr_open",
                False,
                "",
            ),
            (
                {"state": "OPEN", "mergedAt": None, "mergeCommit": None, "url": "https://gh/pull/2", "number": 2, "headRefOid": "2" * 40, "reviewDecision": "REVIEW_REQUIRED"},
                "awaiting_review",
                False,
                "",
            ),
            (
                {"state": "MERGED", "mergedAt": "2026-12-07T18:00:00Z", "mergeCommit": {"oid": "f" * 40}, "url": "https://gh/pull/3", "number": 3, "headRefOid": "3" * 40},
                "merged",
                True,
                "f" * 40,
            ),
            (
                {"state": "CLOSED", "mergedAt": None, "mergeCommit": None, "url": "https://gh/pull/4", "number": 4, "headRefOid": "4" * 40},
                "closed",
                False,
                "",
            ),
        ]
        for payload, expected_status, expected_merged, expected_commit in scenarios:
            seen_cmds: list[list[str]] = []

            def runner(cmd: Sequence[str], _p: Mapping[str, Any] = payload, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                return _completed(cmd, returncode=0, stdout=json.dumps(_p))

            provider = GitHubDeliveryProvider(runner=runner)
            task = TaskSpec(id="T10", title="Test sync", pr_number=payload["number"])
            res = provider.sync_status(task)
            self.assertEqual(res.status, expected_status)
            self.assertEqual(res.merged, expected_merged)
            self.assertEqual(res.merge_commit, expected_commit)
            self.assertIn("state,mergedAt,mergeCommit,url,number,headRefOid", seen_cmds[0])

    def test_github_ci_provider_watches_in_progress_and_enforces_head_sha(self) -> None:
        expected_sha = "a" * 40
        stale_sha = "b" * 40
        calls: list[list[str]] = []

        def watch_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            calls.append(argv)
            if argv[:3] == ["gh", "run", "list"]:
                return _completed(
                    argv,
                    stdout=json.dumps(
                        [
                            {
                                "databaseId": 5001,
                                "workflowName": "CI",
                                "status": "in_progress",
                                "conclusion": "",
                                "headSha": expected_sha,
                                "url": "https://github.com/acme/repo/actions/runs/5001",
                            }
                        ]
                    ),
                )
            if argv[:3] == ["gh", "run", "watch"]:
                return _completed(argv, returncode=0, stdout="Completed\n")
            if argv[:3] == ["gh", "run", "view"]:
                return _completed(
                    argv,
                    stdout=json.dumps(
                        {
                            "databaseId": 5001,
                            "workflowName": "CI",
                            "status": "completed",
                            "conclusion": "success",
                            "headSha": expected_sha,
                            "url": "https://github.com/acme/repo/actions/runs/5001",
                        }
                    ),
                )
            raise AssertionError(f"Unexpected command: {argv}")

        ci = GitHubCiProvider(repo="acme/repo", runner=watch_runner)
        results = ci.trigger_or_watch(branch="task/t01", head_sha=expected_sha, workflows=("ci.yml",))
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].passed)
        self.assertEqual(results[0].head_sha, expected_sha)
        self.assertEqual(results[0].run_id, "5001")
        self.assertTrue(any(c[:3] == ["gh", "run", "watch"] for c in calls))

        # Stale run with a different headSha MUST fail even if conclusion == success!
        def mismatch_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return _completed(
                cmd,
                stdout=json.dumps(
                    [
                        {
                            "databaseId": 5002,
                            "workflowName": "CI",
                            "status": "completed",
                            "conclusion": "success",
                            "headSha": stale_sha,
                            "url": "https://github.com/acme/repo/actions/runs/5002",
                        }
                    ]
                ),
            )

        ci_bad = GitHubCiProvider(runner=mismatch_runner)
        bad_results = ci_bad.get_status(branch="task/t01", head_sha=expected_sha, workflows=("ci.yml",))
        self.assertEqual(len(bad_results), 1)
        self.assertFalse(bad_results[0].passed)
        self.assertTrue(bad_results[0].details.get("sha_mismatch"))
        self.assertEqual(bad_results[0].head_sha, stale_sha)

    def test_delivery_merge_owners_dry_run_and_ci_missing_or_failed_runs(self) -> None:
        task = TaskSpec(id="T11", title="Enable auto merge")

        # dry_run executes zero commands
        called: list[list[str]] = []

        def fail_if_called(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            called.append(list(cmd))
            raise AssertionError("Should not execute subprocess during dry_run")

        dry_provider = GitHubDeliveryProvider(repo="acme/repo", runner=fail_if_called)
        dry_res = dry_provider.deliver(task, branch="task/t11", base_branch="main", body="Test", dry_run=True)
        self.assertEqual(dry_res.status, "dry_run")
        self.assertEqual(called, [])
        self.assertTrue(dry_res.details["planned_commands"])

        # merge_owner="auto" calls `gh pr merge --auto`
        auto_cmds: list[list[str]] = []

        def auto_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            auto_cmds.append(argv)
            if argv[:3] == ["gh", "pr", "view"]:
                return _completed(argv, returncode=1, stderr="none")
            if argv[:3] == ["gh", "pr", "create"]:
                return _completed(argv, stdout="https://github.com/acme/repo/pull/55\n")
            if argv[:3] == ["gh", "pr", "merge"]:
                return _completed(argv, stdout="Auto-merge enabled\n")
            raise AssertionError(f"Unexpected cmd: {argv}")

        auto_provider = GitHubDeliveryProvider(runner=auto_runner)
        auto_res = auto_provider.deliver(task, branch="task/t11", merge_owner="auto")
        self.assertTrue(auto_res.details["auto_merge_enabled"])
        self.assertFalse(auto_res.merged)
        self.assertTrue(any("--auto" in c for c in auto_cmds if c[:3] == ["gh", "pr", "merge"]))

        # merge_owner="harness" merges directly and transitions to merged
        def harness_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            if argv[:3] == ["gh", "pr", "view"] and argv[3] == "task/t11":
                return _completed(argv, returncode=1, stderr="none")
            if argv[:3] == ["gh", "pr", "create"]:
                return _completed(argv, stdout="https://github.com/acme/repo/pull/56\n")
            if argv[:3] == ["gh", "pr", "merge"]:
                return _completed(argv, stdout="Merged\n")
            if argv[:3] == ["gh", "pr", "view"] and argv[3] == "56":
                return _completed(
                    argv,
                    stdout=json.dumps(
                        {
                            "state": "MERGED",
                            "mergedAt": "2026-12-07T20:00:00Z",
                            "mergeCommit": {"oid": "9" * 40},
                            "url": "https://github.com/acme/repo/pull/56",
                            "number": 56,
                            "headRefOid": "8" * 40,
                        }
                    ),
                )
            raise AssertionError(f"Unexpected cmd: {argv}")

        h_provider = GitHubDeliveryProvider(runner=harness_runner)
        h_res = h_provider.deliver(task, branch="task/t11", merge_owner="harness")
        self.assertTrue(h_res.merged)
        self.assertEqual(h_res.status, "merged")
        self.assertEqual(h_res.merge_commit, "9" * 40)

        # Missing CI workflow run and failed CI workflow run
        ci_empty = GitHubCiProvider(runner=lambda cmd, **kw: _completed(cmd, stdout="[]"))
        empty_res = ci_empty.get_status(branch="task/t11", head_sha="a" * 40, workflows=("ci.yml",))
        self.assertEqual(len(empty_res), 1)
        self.assertFalse(empty_res[0].passed)
        self.assertEqual(empty_res[0].conclusion, "missing")

        ci_fail = GitHubCiProvider(
            runner=lambda cmd, **kw: _completed(
                cmd,
                stdout=json.dumps(
                    [
                        {
                            "databaseId": 7001,
                            "workflowName": "CI",
                            "status": "completed",
                            "conclusion": "failure",
                            "headSha": "a" * 40,
                            "url": "https://github.com/acme/repo/actions/runs/7001",
                        }
                    ]
                ),
            )
        )
        fail_res = ci_fail.trigger_or_watch(branch="task/t11", head_sha="a" * 40, workflows=("ci.yml",))
        self.assertEqual(len(fail_res), 1)
        self.assertFalse(fail_res[0].passed)
        self.assertEqual(fail_res[0].conclusion, "failure")


# ---------------------------------------------------------------------------
# 3. Hybrid & CI Verification (`core/ci_verify.py`)
# ---------------------------------------------------------------------------


class TestCiVerify(unittest.TestCase):
    def test_local_mode_passes_and_emits_empty_ci_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            head_sha, tree_sha = _init_temp_git_repo(repo)

            res = verify_task_with_mode(
                mode="local",
                worktree=repo,
                local_commands=("python3 -c 'print(123)'",),
            )
            self.assertTrue(res.passed)
            self.assertTrue(res.local_passed)
            self.assertEqual(res.head_sha, head_sha)
            self.assertEqual(res.tree_sha, tree_sha)
            self.assertEqual(dict(res.ci_evidence), {})
            self.assertEqual(res.exit_codes, (0,))

    def test_ci_mode_rejects_dirty_worktree_pushes_and_enforces_head_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            head_sha, _ = _init_temp_git_repo(repo)

            # Dirty worktree rejected before CI
            (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
            spy_ok = _SpyCiProvider(
                [
                    CiCheckResult(
                        provider="github_actions",
                        run_id="101",
                        workflow_name="ci.yml",
                        conclusion="success",
                        head_sha=head_sha,
                        run_url="https://github.com/acme/repo/actions/runs/101",
                        passed=True,
                    )
                ]
            )
            with self.assertRaises(CiVerificationError) as dirty_ctx:
                verify_task_with_mode(
                    mode="ci",
                    worktree=repo,
                    branch="task/t01",
                    ci_workflows=("ci.yml",),
                    ci_provider=spy_ok,
                )
            self.assertEqual(dirty_ctx.exception.code, "DIRTY_WORKTREE")
            self.assertEqual(len(spy_ok.calls), 0)

            # Clean up dirty file and mock `git push`
            (repo / "dirty.txt").unlink()
            push_calls: list[tuple[str, ...]] = []

            def wrapped_git(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[str]:
                if args and args[0] == "push":
                    push_calls.append(args)
                    return _completed(["git", *args], returncode=0, stdout="pushed\n")
                return run_git(cwd, *args)

            ci_res = verify_task_with_mode(
                mode="ci",
                worktree=repo,
                branch="task/t01",
                ci_workflows=("ci.yml",),
                ci_provider=spy_ok,
                push_before_ci=True,
                git_runner=wrapped_git,
            )
            self.assertTrue(ci_res.passed)
            self.assertTrue(ci_res.ci_passed)
            self.assertEqual(len(push_calls), 1)
            self.assertEqual(push_calls[0], ("push", "-u", "origin", "task/t01"))
            self.assertEqual(ci_res.ci_evidence["head_sha"], head_sha)
            self.assertTrue(ci_res.ci_evidence["sha_verified"])
            self.assertEqual(validate_ci_evidence(ci_res.ci_evidence, expected_head_sha=head_sha), [])

            # Head SHA mismatch MUST be rejected even if provider claimed passed=True!
            spy_mismatch = _SpyCiProvider(
                [
                    CiCheckResult(
                        provider="github_actions",
                        run_id="102",
                        workflow_name="ci.yml",
                        conclusion="success",
                        head_sha="0" * 40,
                        passed=True,
                    )
                ]
            )
            bad_res = verify_task_with_mode(
                mode="ci",
                worktree=repo,
                branch="task/t01",
                ci_workflows=("ci.yml",),
                ci_provider=spy_mismatch,
            )
            self.assertFalse(bad_res.passed)
            self.assertFalse(bad_res.ci_passed)
            self.assertFalse(bad_res.ci_evidence["sha_verified"])
            self.assertTrue(any("HEAD_SHA_MISMATCH" in err for err in bad_res.errors))
            self.assertTrue(validate_ci_evidence(bad_res.ci_evidence, expected_head_sha=head_sha))

    def test_hybrid_mode_skips_ci_on_local_failure_and_combines_evidence_on_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            head_sha, tree_sha = _init_temp_git_repo(repo)
            spy_ci = _SpyCiProvider(
                [
                    CiCheckResult(
                        provider="github_actions",
                        run_id="777",
                        workflow_name="e2e.yml",
                        conclusion="success",
                        head_sha=head_sha,
                        run_url="https://github.com/acme/repo/actions/runs/777",
                        passed=True,
                        details={"requested_workflow": "e2e.yml"},
                    )
                ]
            )

            # 1. Local fails -> CI MUST NOT be called
            fail_res = verify_task_with_mode(
                mode="hybrid",
                worktree=repo,
                branch="task/t05",
                local_commands=("python3 -c 'import sys; sys.exit(2)'",),
                ci_workflows=("e2e.yml",),
                ci_provider=spy_ci,
            )
            self.assertFalse(fail_res.passed)
            self.assertFalse(fail_res.local_passed)
            self.assertFalse(fail_res.ci_passed)
            self.assertEqual(len(spy_ci.calls), 0)
            self.assertTrue(fail_res.ci_evidence.get("skipped"))

            # 2. Local passes -> CI runs and produces receipt-ready ci_evidence
            ok_res = verify_task_with_mode(
                mode="hybrid",
                worktree=repo,
                branch="task/t05",
                local_commands=("python3 -c 'print(\"ok\")'",),
                ci_workflows=("e2e.yml",),
                ci_provider=spy_ci,
            )
            self.assertTrue(ok_res.passed)
            self.assertTrue(ok_res.local_passed)
            self.assertTrue(ok_res.ci_passed)
            self.assertEqual(len(spy_ci.calls), 1)
            self.assertEqual(ok_res.ci_evidence["mode"], "hybrid")
            self.assertEqual(ok_res.ci_evidence["head_sha"], head_sha)
            self.assertTrue(ok_res.ci_evidence["passed"])

            # Verify HMAC receipt signing compatibility with `ci_evidence`
            key = b"k" * 64
            receipt = sign_receipt(
                VerificationReceipt(
                    task_id="T05",
                    agent_id="worker-1",
                    attempt=1,
                    verified_at="2026-12-07T19:00:00Z",
                    head_sha=ok_res.head_sha,
                    tree_sha=tree_sha,
                    commands=ok_res.commands,
                    passed=ok_res.passed,
                    exit_codes=ok_res.exit_codes,
                    worktree_path=str(repo),
                    ci_evidence=ok_res.ci_evidence,
                ),
                key,
            )
            self.assertTrue(receipt_signature_valid(receipt, key))
            self.assertEqual(receipt.to_dict()["ci_evidence"]["head_sha"], head_sha)

    def test_resolve_verification_config_from_workflow_and_overrides(self) -> None:
        wf = {
            "verification": {
                "mode": "hybrid",
                "local_commands": ["python3 -m unittest"],
                "ci_workflows": ["ci.yml", "e2e.yml"],
            }
        }
        cfg = resolve_verification_config(wf)
        self.assertEqual(cfg["mode"], "hybrid")
        self.assertEqual(cfg["local_commands"], ["python3 -m unittest"])
        self.assertEqual(cfg["ci_workflows"], ["ci.yml", "e2e.yml"])

        override = resolve_verification_config(wf, explicit_mode="ci", explicit_ci_workflows=["smoke.yml"])
        self.assertEqual(override["mode"], "ci")
        self.assertEqual(override["ci_workflows"], ["smoke.yml"])


# ---------------------------------------------------------------------------
# 4. Delivery Orchestration, Stacked PRs, Stealth Body & Sync (`core/delivery.py`)
# ---------------------------------------------------------------------------


class TestDeliveryOrchestration(unittest.TestCase):
    def test_resolve_delivery_policy_never_silently_defaults_strategy(self) -> None:
        with self.assertRaises(DeliveryError) as ctx:
            resolve_delivery_policy()
        self.assertEqual(ctx.exception.code, "STRATEGY_REQUIRED")

        policy = resolve_delivery_policy(
            workflow_delivery={"strategy": "pull-request", "merge_owner": "human", "dependent_policy": "stacked_pr"},
            config_delivery={"strategy": "local-merge"},
        )
        self.assertEqual(policy.strategy, "pull-request")
        self.assertEqual(policy.merge_owner, "human")
        self.assertEqual(policy.dependent_policy, "stacked_pr")

        explicit = resolve_delivery_policy(
            strategy="branch-only",
            workflow_delivery={"strategy": "pull-request"},
        )
        self.assertEqual(explicit.strategy, "branch-only")

    def test_local_merge_strategy_merges_branch_in_real_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            _init_temp_git_repo(repo)
            run_git(repo, "checkout", "-b", "task/t01")
            (repo / "feature.txt").write_text("hello\n", encoding="utf-8")
            run_git(repo, "add", "feature.txt")
            run_git(repo, "commit", "-m", "Add feature")
            run_git(repo, "checkout", "main")

            task = TaskSpec(id="T01", title="Add feature file", capability="L2")
            policy = DeliveryPolicy(strategy="local-merge", base_branch="main", stealth=False)

            dry = deliver_task(task, policy=policy, branch="task/t01", repo_root=repo, dry_run=True)
            self.assertEqual(dry.status, "dry_run")
            self.assertFalse(dry.merged)
            self.assertIn("Harness-Task: T01", dry.details["message"])

            res = deliver_task(task, policy=policy, branch="task/t01", repo_root=repo)
            self.assertTrue(res.merged)
            self.assertEqual(res.status, "merged")
            self.assertEqual(len(res.merge_commit), 40)
            self.assertTrue((repo / "feature.txt").is_file())

    def test_pull_request_stacked_pr_and_branch_only_strategies(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            head_sha, tree_sha = _init_temp_git_repo(repo)

            push_log: list[tuple[str, ...]] = []

            def mocked_git(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[str]:
                if args and args[0] == "push":
                    push_log.append(args)
                    return _completed(["git", *args], returncode=0)
                return run_git(cwd, *args)

            gh_calls: list[list[str]] = []

            def mocked_gh(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                argv = list(cmd)
                gh_calls.append(argv)
                if argv[:3] == ["gh", "pr", "view"]:
                    return _completed(argv, returncode=1, stderr="none")
                if argv[:3] == ["gh", "pr", "create"]:
                    return _completed(argv, returncode=0, stdout="https://github.com/acme/repo/pull/15\n")
                raise AssertionError(f"Unexpected gh cmd: {argv}")

            provider = GitHubDeliveryProvider(repo="acme/repo", runner=mocked_gh)
            parent = TaskSpec(id="T01", title="Core auth", status=TaskStatus.AWAITING_REVIEW, pr_number=14)
            child = TaskSpec(
                id="T02",
                title="Auth middleware",
                depends_on=("T01",),
                dod=("Middleware validates JWT", "Unit tests pass"),
            )

            self.assertFalse(dependency_satisfied(parent.status, dependent_policy="wait_for_merge"))
            self.assertTrue(dependency_satisfied(parent.status, dependent_policy="stacked_pr"))

            base, stacked = resolve_delivery_base_branch(
                child,
                dependent_policy="stacked_pr",
                tasks_by_id={"T01": parent, "T02": child},
            )
            self.assertEqual(base, "task/t01")
            self.assertTrue(stacked)

            receipt = VerificationReceipt(
                task_id="T02",
                agent_id="worker-2",
                attempt=1,
                verified_at="2026-12-07T19:30:00Z",
                head_sha=head_sha,
                tree_sha=tree_sha,
                commands=("python3 -m unittest",),
                passed=True,
                exit_codes=(0,),
                hmac_sha256="c" * 64,
            )
            ci_ev = build_ci_evidence(
                [
                    CiCheckResult(
                        provider="github_actions",
                        run_id="900",
                        workflow_name="CI",
                        conclusion="success",
                        head_sha=head_sha,
                        run_url="https://github.com/acme/repo/actions/runs/900",
                        passed=True,
                    )
                ],
                expected_head_sha=head_sha,
            )

            policy = DeliveryPolicy(
                strategy="pull-request",
                merge_owner="human",
                dependent_policy="stacked_pr",
                stealth=False,
            )
            res = deliver_task(
                child,
                policy=policy,
                branch="task/t02",
                repo_root=repo,
                delivery_provider=provider,
                receipt=receipt,
                ci_evidence=ci_ev,
                cross_repo_links=("https://github.com/acme/frontend/pull/88",),
                tasks_by_id={"T01": parent, "T02": child},
                git_runner=mocked_git,
            )
            self.assertEqual(res.pr_number, 15)
            self.assertEqual(res.status, "awaiting_review")
            self.assertEqual(push_log[-1], ("push", "-u", "origin", "task/t02"))
            create_cmd = [c for c in gh_calls if c[:3] == ["gh", "pr", "create"]][0]
            self.assertEqual(create_cmd[create_cmd.index("--base") + 1], "task/t01")
            body_sent = create_cmd[create_cmd.index("--body") + 1]
            self.assertIn("- [x] Middleware validates JWT", body_sent)
            self.assertIn("https://github.com/acme/frontend/pull/88", body_sent)
            self.assertIn("Harness-Task: T02", body_sent)

            # Branch-only delivery
            bo_res = deliver_task(
                child,
                policy=DeliveryPolicy(strategy="branch-only", remote="origin", push=True),
                branch="task/t02",
                repo_root=repo,
                git_runner=mocked_git,
            )
            self.assertEqual(bo_res.strategy, "branch-only")
            self.assertEqual(bo_res.status, "delivered")
            self.assertFalse(bo_res.merged)

    def test_stealth_pr_body_contains_zero_harness_strings(self) -> None:
        task = TaskSpec(
            id="T33",
            title="Optimize image cache",
            capability="L3",
            dod=("Cache hit rate improved", "No memory leaks"),
        )
        receipt = VerificationReceipt(
            task_id="T33",
            agent_id="worker-1",
            attempt=1,
            verified_at="2026-12-07T19:40:00Z",
            head_sha="a" * 40,
            tree_sha="b" * 40,
            commands=("pytest tests/test_cache.py",),
            passed=True,
            exit_codes=(0,),
            hmac_sha256="d" * 64,
        )
        body = render_pr_body(
            task,
            summary="Optimized LRU cache eviction.\nHarness-Task: T33\nManaged by agent-harness",
            receipt=receipt,
            stealth=True,
        )
        self.assertIn("Optimized LRU cache eviction.", body)
        self.assertIn("- [x] Cache hit rate improved", body)
        self.assertIn("`pytest tests/test_cache.py` — PASS", body)
        self.assertNotIn("Harness-", body)
        self.assertNotIn("agent-harness", body.lower())
        self.assertNotIn("d" * 64, body)

        # Direct scrub helper sanity check
        self.assertEqual(
            scrub_stealth_text("Clean line\nHarness-Task: X1\nCreated by agent-harness\n"),
            "Clean line",
        )

    def test_sync_deliveries_transitions_merged_prs_and_unlocks_dependents(self) -> None:
        t1 = TaskSpec(
            id="T01",
            title="Backend schema",
            status=TaskStatus.AWAITING_REVIEW,
            pr_number=101,
            pr_url="https://github.com/acme/repo/pull/101",
            delivery_status="awaiting_review",
        )
        t2 = TaskSpec(
            id="T02",
            title="Frontend client",
            status=TaskStatus.PR_OPEN,
            pr_number=102,
            pr_url="https://github.com/acme/repo/pull/102",
            delivery_status="pr_open",
        )
        t3 = TaskSpec(
            id="T03",
            title="Integration tests",
            depends_on=("T01",),
            status=TaskStatus.PENDING,
        )
        t4 = TaskSpec(
            id="T04",
            title="Release bundle",
            depends_on=("T01", "T02"),
            status=TaskStatus.PENDING,
        )

        def sync_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = list(cmd)
            ref = argv[3]
            if ref == "101":
                return _completed(
                    argv,
                    stdout=json.dumps(
                        {
                            "state": "MERGED",
                            "mergedAt": "2026-12-07T19:50:00Z",
                            "mergeCommit": {"oid": "e" * 40},
                            "url": "https://github.com/acme/repo/pull/101",
                            "number": 101,
                            "headRefOid": "1" * 40,
                        }
                    ),
                )
            if ref == "102":
                return _completed(
                    argv,
                    stdout=json.dumps(
                        {
                            "state": "OPEN",
                            "mergedAt": None,
                            "mergeCommit": None,
                            "url": "https://github.com/acme/repo/pull/102",
                            "number": 102,
                            "headRefOid": "2" * 40,
                            "isDraft": True,
                        }
                    ),
                )
            raise AssertionError(f"Unexpected PR ref: {ref}")

        provider = GitHubDeliveryProvider(runner=sync_runner)
        board = _FakeBoard([t1, t2, t3, t4])

        transitions = sync_deliveries([t1, t2, t3, t4], delivery_provider=provider, board=board)
        self.assertEqual(len(transitions), 1)
        tr = transitions[0]
        self.assertEqual(tr.task_id, "T01")
        self.assertEqual(tr.previous_status, "awaiting_review")
        self.assertEqual(tr.new_status, "merged")
        self.assertTrue(tr.merged)
        self.assertEqual(tr.merge_commit, "e" * 40)
        # T03 only depends on T01 -> unlocked! T04 still waits on T02 -> NOT unlocked yet.
        self.assertEqual(tr.unlocked_dependents, ("T03",))
        self.assertEqual(board.updates, [("T01", TaskStatus.MERGED, "e" * 40)])

    def test_ambiguous_stacked_base_and_missing_ci_provider_rejected(self) -> None:
        p1 = TaskSpec(id="T01", title="P1", status=TaskStatus.AWAITING_REVIEW)
        p2 = TaskSpec(id="T02", title="P2", status=TaskStatus.PR_OPEN)
        child = TaskSpec(id="T03", title="Child", depends_on=("T01", "T02"))

        with self.assertRaises(DeliveryError) as ctx:
            resolve_delivery_base_branch(
                child,
                dependent_policy="stacked_pr",
                tasks_by_id={"T01": p1, "T02": p2, "T03": child},
            )
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_STACK_BASE")

        with tempfile.TemporaryDirectory() as tmpdir:
            repo = pathlib.Path(tmpdir)
            _init_temp_git_repo(repo)
            with self.assertRaises(CiVerificationError) as ci_ctx:
                verify_task_with_mode(mode="ci", worktree=repo, ci_provider=None)
            self.assertEqual(ci_ctx.exception.code, "CI_PROVIDER_REQUIRED")


if __name__ == "__main__":
    unittest.main()
