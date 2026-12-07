"""
GitHub Delivery & CI Providers backed by the `gh` CLI via subprocess.

Implements both `DeliveryProvider` and `CiProvider` Protocols from
`agent_harness.core.ports` with zero external Python runtime dependencies
(Python 3.10+ stdlib only; `gh` CLI invoked through an injectable `runner`
callable for 100% deterministic offline unit tests).
"""

from __future__ import annotations

import inspect
import json
import pathlib
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from agent_harness.core.ports import (
    CiCheckResult,
    DeliveryResult,
    HarnessError,
    ProviderConfigError,
    TaskSpec,
    TaskStatus,
)
from agent_harness.providers.registry import ProviderURI

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]

GITHUB_PROVIDER_NAME = "github_actions"
PR_VIEW_JSON_FIELDS = "state,mergedAt,mergeCommit,url,number,headRefOid"
RUN_JSON_FIELDS = "databaseId,workflowName,status,conclusion,headSha,url"

_PR_URL_RE = re.compile(r"https?://[^\s]+/pull/(\d+)")
_HARNESS_TRAILER_LINE_RE = re.compile(r"^\s*Harness-[A-Za-z0-9_-]+\s*:.*$", re.IGNORECASE)
_HARNESS_COMMENT_RE = re.compile(r"<!--\s*agent-harness[^>]*-->", re.IGNORECASE)
_HARNESS_BRANDING_LINE_RE = re.compile(
    r"^\s*(?:[-*_]\s*)?(?:generated|managed|verified|created|delivered)\s+(?:by|with)\s+agent[- ]harness.*$",
    re.IGNORECASE,
)
_HARNESS_INLINE_TOKEN_RE = re.compile(r"\bagent[- ]harness\b", re.IGNORECASE)
_HARNESS_TITLE_PREFIX_RE = re.compile(r"^\s*\[?\s*(?:agent[- ]harness|harness-[a-z0-9_-]+)\s*\]?\s*[:\-]?\s*", re.IGNORECASE)
_IN_PROGRESS_RUN_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "pending", "requested", "action_required"}
)


class GitHubProviderError(HarnessError):
    """Raised when a GitHub CLI (`gh`) or remote Git delivery/CI operation fails."""

    def __init__(self, code: str, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.returncode = returncode
        self.stderr = stderr


def _default_runner(
    cmd: Sequence[str],
    *,
    cwd: pathlib.Path | str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _invoke_runner(
    runner: CommandRunner,
    cmd: Sequence[str],
    *,
    cwd: pathlib.Path | str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke either `subprocess.run` or a custom mock `runner` cleanly."""
    argv = list(cmd)
    if runner is subprocess.run:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    candidate_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "capture_output": True,
        "text": True,
    }
    if timeout is not None:
        candidate_kwargs["timeout"] = timeout

    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return runner(argv, **candidate_kwargs)

    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return runner(argv, **candidate_kwargs)

    filtered = {
        k: v
        for k, v in candidate_kwargs.items()
        if k in params and params[k].kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return runner(argv, **filtered)


def scrub_stealth_text(text: str) -> str:
    """
    Remove all `Harness-*` trailers and `agent-harness` branding from PR bodies.

    Used as defense-in-depth whenever `stealth=True` so stealth PRs leave zero
    harness metadata or tool branding behind on GitHub.
    """
    if not text:
        return ""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = _HARNESS_COMMENT_RE.sub("", raw_line)
        if _HARNESS_TRAILER_LINE_RE.match(line):
            continue
        if _HARNESS_BRANDING_LINE_RE.match(line):
            continue
        if _HARNESS_INLINE_TOKEN_RE.search(line):
            line = _HARNESS_INLINE_TOKEN_RE.sub("", line)
            line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
            if not line.strip() or line.strip() in ("-", "*", "_", "---"):
                continue
        cleaned_lines.append(line)

    # Collapse runs of >2 blank lines and strip trailing separator lines.
    collapsed: list[str] = []
    blank_streak = 0
    for line in cleaned_lines:
        if not line.strip():
            blank_streak += 1
            if blank_streak <= 1:
                collapsed.append("")
        else:
            blank_streak = 0
            collapsed.append(line.rstrip())

    while collapsed and (not collapsed[-1].strip() or collapsed[-1].strip() == "---"):
        collapsed.pop()
    while collapsed and not collapsed[0].strip():
        collapsed.pop(0)
    return "\n".join(collapsed)


def scrub_stealth_title(title: str, *, fallback: str = "") -> str:
    """Strip any `Harness-*` or `agent-harness` branding from a PR title."""
    cleaned = _HARNESS_TITLE_PREFIX_RE.sub("", title or "")
    cleaned = _HARNESS_INLINE_TOKEN_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -:\t")
    if cleaned:
        return cleaned
    return (fallback or "").strip()


def _parse_json_output(raw: str, *, context: str) -> Any:
    text = (raw or "").strip()
    if not text:
        raise GitHubProviderError("EMPTY_OUTPUT", f"Expected JSON output from {context}, got empty stdout")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise GitHubProviderError("INVALID_JSON", f"Failed to parse JSON from {context}: {exc}") from exc


def _extract_pr_url_and_number(stdout: str) -> tuple[str, int | None]:
    text = (stdout or "").strip()
    if not text:
        return "", None
    match = _PR_URL_RE.search(text)
    if match:
        return match.group(0), int(match.group(1))
    # Fallback: attempt JSON parsing in case a wrapper/mock returns JSON directly.
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, Mapping):
                url = str(data.get("url") or "")
                num = data.get("number")
                return url, int(num) if num is not None else None
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return "", None


def _normalize_pr_status(
    data: Mapping[str, Any],
    *,
    task: TaskSpec | None = None,
) -> tuple[str, bool, str]:
    """
    Normalize a `gh pr view --json ...` payload into `(status, merged, merge_commit)`.

    Normalized statuses: `pr_open`, `awaiting_review`, `merged`, `closed`.
    """
    state = str(data.get("state") or "").strip().upper()
    merged_at = str(data.get("mergedAt") or "").strip()
    raw_merge_commit = data.get("mergeCommit")
    if isinstance(raw_merge_commit, Mapping):
        merge_commit = str(raw_merge_commit.get("oid") or "").strip()
    elif raw_merge_commit:
        merge_commit = str(raw_merge_commit).strip()
    else:
        merge_commit = ""

    if state == "MERGED" or bool(merged_at):
        return TaskStatus.MERGED.value, True, merge_commit
    if state == "CLOSED":
        return "closed", False, ""

    is_draft = bool(data.get("isDraft", False))
    review_decision = str(data.get("reviewDecision") or "").strip().upper()
    if is_draft:
        return TaskStatus.PR_OPEN.value, False, ""
    if review_decision in ("REVIEW_REQUIRED", "CHANGES_REQUESTED", "APPROVED"):
        return TaskStatus.AWAITING_REVIEW.value, False, ""
    if task is not None and (
        task.status == TaskStatus.AWAITING_REVIEW or task.delivery_status == TaskStatus.AWAITING_REVIEW.value
    ):
        return TaskStatus.AWAITING_REVIEW.value, False, ""
    return TaskStatus.PR_OPEN.value, False, ""


def _resolve_repo_and_remote(
    *,
    repo: str,
    target: str,
    remote: str,
    params: Mapping[str, Any] | None,
) -> tuple[str, str]:
    params_map = dict(params or {})
    resolved_repo = (repo or str(params_map.get("repo") or "")).strip()
    resolved_remote = (str(params_map.get("remote") or "") or remote or "origin").strip()
    cleaned_target = (target or "").strip().strip("/")
    if not resolved_repo and cleaned_target:
        if "/" in cleaned_target:
            resolved_repo = cleaned_target
        elif cleaned_target not in ("default", "auto") and not params_map.get("remote"):
            resolved_remote = cleaned_target
    return resolved_repo, resolved_remote


class GitHubDeliveryProvider:
    """
    `DeliveryProvider` adapter backed by the GitHub CLI (`gh`).

    Supports creating and updating pull requests (including stacked PRs via
    `--base`), stealth body/title scrubbing (`stealth=True`), merge ownership
    modes (`human`, `harness`, `auto`), and PR status synchronization via
    `gh pr view --json state,mergedAt,mergeCommit,url,number,headRefOid`.
    """

    def __init__(
        self,
        *,
        root: pathlib.Path | str | None = None,
        repo: str = "",
        target: str = "",
        remote: str = "origin",
        gh_bin: str = "gh",
        git_bin: str = "git",
        runner: CommandRunner | None = None,
        params: Mapping[str, Any] | None = None,
        uri: Any = None,
    ) -> None:
        self.root = pathlib.Path(root).resolve() if root is not None else None
        params_map = dict(params or {})
        self.repo, self.remote = _resolve_repo_and_remote(
            repo=repo,
            target=target,
            remote=remote,
            params=params_map,
        )
        self.gh_bin = str(params_map.get("gh_bin") or gh_bin or "gh").strip()
        self.git_bin = str(params_map.get("git_bin") or git_bin or "git").strip()
        self._runner: CommandRunner = runner or _default_runner
        self.uri = uri

    @classmethod
    def from_uri(
        cls,
        uri: ProviderURI,
        *,
        root: pathlib.Path | str | None = None,
        runner: CommandRunner | None = None,
        **kwargs: Any,
    ) -> GitHubDeliveryProvider:
        return cls(
            root=root,
            target=uri.target,
            params=dict(uri.params),
            uri=uri,
            runner=runner,
            **kwargs,
        )

    def _gh_cmd(self, *args: str) -> list[str]:
        cmd = [self.gh_bin, *args]
        if self.repo:
            cmd.extend(["--repo", self.repo])
        return cmd

    def _run(self, cmd: Sequence[str], *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return _invoke_runner(self._runner, cmd, cwd=self.root, timeout=timeout)
        except FileNotFoundError as exc:
            raise GitHubProviderError(
                "CLI_NOT_FOUND",
                f"Required binary {cmd[0]!r} not found in PATH",
            ) from exc

    def _view_pr(self, ref: str) -> Mapping[str, Any] | None:
        cmd = self._gh_cmd("pr", "view", ref, "--json", PR_VIEW_JSON_FIELDS)
        res = self._run(cmd)
        if res.returncode != 0:
            return None
        parsed = _parse_json_output(res.stdout, context=f"gh pr view {ref}")
        if not isinstance(parsed, Mapping):
            raise GitHubProviderError("INVALID_PAYLOAD", f"Expected JSON object from gh pr view {ref}")
        return parsed

    def deliver(
        self,
        task: TaskSpec,
        *,
        branch: str,
        base_branch: str = "main",
        title: str = "",
        body: str = "",
        strategy: str = "pull-request",
        merge_owner: str = "human",
        stealth: bool = False,
        dry_run: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> DeliveryResult:
        """Create or update a GitHub PR (or push branch-only) for `task`."""
        meta = dict(metadata or {})
        norm_strategy = strategy.strip().lower()
        norm_owner = merge_owner.strip().lower()

        if norm_strategy not in ("pull-request", "branch-only"):
            raise ProviderConfigError(
                f"GitHubDeliveryProvider does not support strategy {strategy!r} "
                "(expected 'pull-request' or 'branch-only')"
            )
        if norm_owner not in ("human", "harness", "auto"):
            raise ProviderConfigError(
                f"Unsupported merge_owner {merge_owner!r} (expected 'human', 'harness', or 'auto')"
            )

        if norm_strategy == "branch-only":
            push_requested = bool(meta.get("push", False))
            push_cmd = [self.git_bin, "push", "-u", self.remote, branch]
            if dry_run:
                return DeliveryResult(
                    strategy="branch-only",
                    task_id=task.id,
                    branch=branch,
                    merged=False,
                    status="dry_run",
                    details={"planned_commands": [push_cmd] if push_requested else [], "remote": self.remote},
                )
            if push_requested:
                push_res = self._run(push_cmd)
                if push_res.returncode != 0:
                    raise GitHubProviderError(
                        "PUSH_FAILED",
                        f"Failed to push branch {branch!r} to {self.remote!r}: {push_res.stderr.strip() or push_res.stdout.strip()}",
                        returncode=push_res.returncode,
                        stderr=push_res.stderr,
                    )
            return DeliveryResult(
                strategy="branch-only",
                task_id=task.id,
                branch=branch,
                merged=False,
                status=TaskStatus.DELIVERED.value,
                details={"remote": self.remote, "pushed": push_requested},
            )

        # pull-request strategy
        raw_title = title.strip() if title else (task.title if stealth else f"{task.id}: {task.title}")
        pr_title = scrub_stealth_title(raw_title, fallback=task.title) if stealth else raw_title
        pr_body = scrub_stealth_text(body) if stealth else body
        draft = bool(meta.get("draft", False))
        labels = [str(lbl) for lbl in (meta.get("labels") or ()) if str(lbl).strip()]
        stacked = bool(meta.get("stacked", base_branch != "main"))
        push_requested = bool(meta.get("push", False))

        create_cmd = self._gh_cmd(
            "pr",
            "create",
            "--head",
            branch,
            "--base",
            base_branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        )
        if draft:
            create_cmd.append("--draft")
        for lbl in labels:
            create_cmd.extend(["--label", lbl])

        if dry_run:
            planned: list[list[str]] = []
            if push_requested:
                planned.append([self.git_bin, "push", "-u", self.remote, branch])
            planned.append(create_cmd)
            return DeliveryResult(
                strategy="pull-request",
                task_id=task.id,
                branch=branch,
                merged=False,
                status="dry_run",
                details={
                    "base_branch": base_branch,
                    "stacked": stacked,
                    "merge_owner": norm_owner,
                    "stealth": stealth,
                    "title": pr_title,
                    "body": pr_body,
                    "planned_commands": planned,
                },
            )

        if push_requested:
            push_res = self._run([self.git_bin, "push", "-u", self.remote, branch])
            if push_res.returncode != 0:
                raise GitHubProviderError(
                    "PUSH_FAILED",
                    f"Failed to push branch {branch!r} to {self.remote!r}: {push_res.stderr.strip() or push_res.stdout.strip()}",
                    returncode=push_res.returncode,
                    stderr=push_res.stderr,
                )

        existing = self._view_pr(branch)
        pr_number: int | None = None
        pr_url = ""
        head_ref_oid = ""
        action = "created"

        if existing is not None:
            existing_status, existing_merged, existing_merge_commit = _normalize_pr_status(existing, task=task)
            pr_number = int(existing["number"]) if existing.get("number") is not None else None
            pr_url = str(existing.get("url") or "")
            head_ref_oid = str(existing.get("headRefOid") or "")
            if existing_merged:
                return DeliveryResult(
                    strategy="pull-request",
                    task_id=task.id,
                    branch=branch,
                    merged=True,
                    merge_commit=existing_merge_commit,
                    pr_number=pr_number,
                    pr_url=pr_url,
                    status=TaskStatus.MERGED.value,
                    details={
                        "action": "already_merged",
                        "base_branch": base_branch,
                        "stacked": stacked,
                        "merge_owner": norm_owner,
                        "stealth": stealth,
                        "head_ref_oid": head_ref_oid,
                    },
                )
            if existing_status != "closed" and pr_number is not None:
                edit_cmd = self._gh_cmd(
                    "pr",
                    "edit",
                    str(pr_number),
                    "--title",
                    pr_title,
                    "--body",
                    pr_body,
                    "--base",
                    base_branch,
                )
                edit_res = self._run(edit_cmd)
                if edit_res.returncode != 0:
                    raise GitHubProviderError(
                        "PR_EDIT_FAILED",
                        f"Failed to update PR #{pr_number}: {edit_res.stderr.strip() or edit_res.stdout.strip()}",
                        returncode=edit_res.returncode,
                        stderr=edit_res.stderr,
                    )
                action = "updated"
            else:
                existing = None

        if existing is None:
            create_res = self._run(create_cmd)
            if create_res.returncode != 0:
                raise GitHubProviderError(
                    "PR_CREATE_FAILED",
                    f"Failed to create PR for {branch!r}: {create_res.stderr.strip() or create_res.stdout.strip()}",
                    returncode=create_res.returncode,
                    stderr=create_res.stderr,
                )
            pr_url, pr_number = _extract_pr_url_and_number(create_res.stdout)
            if pr_number is None or not pr_url:
                refreshed = self._view_pr(pr_url or branch)
                if refreshed is not None:
                    if refreshed.get("number") is not None:
                        pr_number = int(refreshed["number"])
                    pr_url = str(refreshed.get("url") or pr_url)
                    head_ref_oid = str(refreshed.get("headRefOid") or "")

        merge_method = str(meta.get("merge_method") or "merge").strip().lower()
        merge_flag = f"--{merge_method}" if merge_method in ("merge", "squash", "rebase") else "--merge"
        merged = False
        merge_commit = ""
        auto_merge_enabled = False

        if norm_owner == "auto" and (pr_number is not None or pr_url):
            target_ref = str(pr_number) if pr_number is not None else pr_url
            auto_res = self._run(self._gh_cmd("pr", "merge", target_ref, "--auto", merge_flag))
            if auto_res.returncode != 0:
                raise GitHubProviderError(
                    "PR_AUTO_MERGE_FAILED",
                    f"Failed to enable auto-merge on PR {target_ref}: {auto_res.stderr.strip() or auto_res.stdout.strip()}",
                    returncode=auto_res.returncode,
                    stderr=auto_res.stderr,
                )
            auto_merge_enabled = True
        elif norm_owner == "harness" and (pr_number is not None or pr_url):
            target_ref = str(pr_number) if pr_number is not None else pr_url
            merge_res = self._run(self._gh_cmd("pr", "merge", target_ref, merge_flag))
            if merge_res.returncode != 0:
                raise GitHubProviderError(
                    "PR_MERGE_FAILED",
                    f"Failed to merge PR {target_ref}: {merge_res.stderr.strip() or merge_res.stdout.strip()}",
                    returncode=merge_res.returncode,
                    stderr=merge_res.stderr,
                )
            refreshed = self._view_pr(target_ref)
            if refreshed is not None:
                _, merged, merge_commit = _normalize_pr_status(refreshed, task=task)
                head_ref_oid = str(refreshed.get("headRefOid") or head_ref_oid)
            else:
                merged = True

        if merged:
            status = TaskStatus.MERGED.value
        elif draft:
            status = TaskStatus.PR_OPEN.value
        else:
            status = TaskStatus.AWAITING_REVIEW.value

        return DeliveryResult(
            strategy="pull-request",
            task_id=task.id,
            branch=branch,
            merged=merged,
            merge_commit=merge_commit,
            pr_number=pr_number,
            pr_url=pr_url,
            status=status,
            details={
                "action": action,
                "base_branch": base_branch,
                "stacked": stacked,
                "merge_owner": norm_owner,
                "auto_merge_enabled": auto_merge_enabled,
                "stealth": stealth,
                "title": pr_title,
                "body": pr_body,
                "head_ref_oid": head_ref_oid,
            },
        )

    def sync_status(
        self,
        task: TaskSpec,
        *,
        branch: str = "",
        pr_number: int | None = None,
        pr_url: str = "",
    ) -> DeliveryResult:
        """Inspect GitHub PR status and return normalized status (`pr_open`/`awaiting_review`/`merged`/`closed`)."""
        effective_branch = branch or f"task/{task.id.lower()}"
        effective_number = pr_number if pr_number is not None else task.pr_number
        effective_url = pr_url or task.pr_url

        if effective_number is not None:
            ref = str(effective_number)
        elif effective_url:
            ref = effective_url
        else:
            ref = effective_branch

        cmd = self._gh_cmd("pr", "view", ref, "--json", PR_VIEW_JSON_FIELDS)
        res = self._run(cmd)
        if res.returncode != 0:
            raise GitHubProviderError(
                "PR_VIEW_FAILED",
                f"Failed to query PR status for {ref!r}: {res.stderr.strip() or res.stdout.strip()}",
                returncode=res.returncode,
                stderr=res.stderr,
            )

        data = _parse_json_output(res.stdout, context=f"gh pr view {ref}")
        if not isinstance(data, Mapping):
            raise GitHubProviderError("INVALID_PAYLOAD", f"Expected JSON object from gh pr view {ref}")

        status, merged, merge_commit = _normalize_pr_status(data, task=task)
        resolved_number = int(data["number"]) if data.get("number") is not None else effective_number
        resolved_url = str(data.get("url") or effective_url)
        head_ref_oid = str(data.get("headRefOid") or "")

        return DeliveryResult(
            strategy="pull-request",
            task_id=task.id,
            branch=effective_branch,
            merged=merged,
            merge_commit=merge_commit,
            pr_number=resolved_number,
            pr_url=resolved_url,
            status=status,
            details={
                "github_state": str(data.get("state") or ""),
                "merged_at": str(data.get("mergedAt") or ""),
                "head_ref_oid": head_ref_oid,
            },
        )


class GitHubCiProvider:
    """
    `CiProvider` adapter backed by GitHub Actions via `gh run list` / `gh run watch`.

    Strictly validates that every CI run's `headSha` matches the expected local
    `head_sha` before marking a `CiCheckResult` as `passed=True`.
    """

    def __init__(
        self,
        *,
        root: pathlib.Path | str | None = None,
        repo: str = "",
        target: str = "",
        gh_bin: str = "gh",
        runner: CommandRunner | None = None,
        params: Mapping[str, Any] | None = None,
        uri: Any = None,
    ) -> None:
        self.root = pathlib.Path(root).resolve() if root is not None else None
        params_map = dict(params or {})
        self.repo, _ = _resolve_repo_and_remote(
            repo=repo,
            target=target,
            remote="origin",
            params=params_map,
        )
        self.gh_bin = str(params_map.get("gh_bin") or gh_bin or "gh").strip()
        self._runner: CommandRunner = runner or _default_runner
        self.uri = uri

    @classmethod
    def from_uri(
        cls,
        uri: ProviderURI,
        *,
        root: pathlib.Path | str | None = None,
        runner: CommandRunner | None = None,
        **kwargs: Any,
    ) -> GitHubCiProvider:
        return cls(
            root=root,
            target=uri.target,
            params=dict(uri.params),
            uri=uri,
            runner=runner,
            **kwargs,
        )

    def _gh_cmd(self, *args: str) -> list[str]:
        cmd = [self.gh_bin, *args]
        if self.repo:
            cmd.extend(["--repo", self.repo])
        return cmd

    def _run(self, cmd: Sequence[str], *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return _invoke_runner(self._runner, cmd, cwd=self.root, timeout=timeout)
        except FileNotFoundError as exc:
            raise GitHubProviderError(
                "CLI_NOT_FOUND",
                f"Required binary {cmd[0]!r} not found in PATH",
            ) from exc

    def _list_runs(
        self,
        *,
        branch: str,
        workflow: str | None = None,
        limit: int = 20,
    ) -> list[Mapping[str, Any]]:
        args = ["run", "list", "--branch", branch, "--limit", str(limit), "--json", RUN_JSON_FIELDS]
        if workflow:
            args.extend(["--workflow", workflow])
        res = self._run(self._gh_cmd(*args))
        if res.returncode != 0:
            raise GitHubProviderError(
                "CI_LIST_FAILED",
                f"Failed to list GitHub Actions runs for branch {branch!r}: {res.stderr.strip() or res.stdout.strip()}",
                returncode=res.returncode,
                stderr=res.stderr,
            )
        parsed = _parse_json_output(res.stdout, context=f"gh run list --branch {branch}")
        if not isinstance(parsed, list):
            raise GitHubProviderError("INVALID_PAYLOAD", "Expected JSON array from gh run list")
        return [item for item in parsed if isinstance(item, Mapping)]

    def _view_run(self, run_id: str) -> Mapping[str, Any]:
        res = self._run(self._gh_cmd("run", "view", str(run_id), "--json", RUN_JSON_FIELDS))
        if res.returncode != 0:
            raise GitHubProviderError(
                "CI_VIEW_FAILED",
                f"Failed to inspect GitHub Actions run {run_id!r}: {res.stderr.strip() or res.stdout.strip()}",
                returncode=res.returncode,
                stderr=res.stderr,
            )
        parsed = _parse_json_output(res.stdout, context=f"gh run view {run_id}")
        if not isinstance(parsed, Mapping):
            raise GitHubProviderError("INVALID_PAYLOAD", f"Expected JSON object from gh run view {run_id}")
        return parsed

    @staticmethod
    def _build_check_result(
        item: Mapping[str, Any],
        *,
        expected_head_sha: str,
        requested_workflow: str = "",
    ) -> CiCheckResult:
        run_id = str(item.get("databaseId") or item.get("id") or "").strip()
        workflow_name = str(item.get("workflowName") or item.get("name") or requested_workflow).strip()
        run_head_sha = str(item.get("headSha") or item.get("head_sha") or "").strip()
        status = str(item.get("status") or "").strip().lower()
        raw_conclusion = str(item.get("conclusion") or "").strip().lower()
        conclusion = raw_conclusion or (status or "unknown")
        run_url = str(item.get("url") or item.get("html_url") or "").strip()

        sha_matched = bool(expected_head_sha) and run_head_sha == expected_head_sha
        completed = status in ("completed", "")
        passed = sha_matched and completed and raw_conclusion == "success"

        details: dict[str, Any] = {
            "status": status or ("completed" if raw_conclusion else "unknown"),
            "expected_head_sha": expected_head_sha,
            "sha_matched": sha_matched,
        }
        if requested_workflow:
            details["requested_workflow"] = requested_workflow
        if not sha_matched:
            details["sha_mismatch"] = True
            details["actual_head_sha"] = run_head_sha

        return CiCheckResult(
            provider=GITHUB_PROVIDER_NAME,
            run_id=run_id,
            workflow_name=workflow_name,
            conclusion=conclusion,
            head_sha=run_head_sha,
            run_url=run_url,
            passed=passed,
            details=details,
        )

    def _select_runs(
        self,
        *,
        branch: str,
        head_sha: str,
        workflows: Sequence[str],
    ) -> list[tuple[Mapping[str, Any] | None, str]]:
        """
        Return `[(run_dict_or_none, requested_workflow), ...]` for the requested workflows.
        """
        selected: list[tuple[Mapping[str, Any] | None, str]] = []
        if workflows:
            for wf in workflows:
                runs = self._list_runs(branch=branch, workflow=wf, limit=10)
                exact = [r for r in runs if str(r.get("headSha") or r.get("head_sha") or "").strip() == head_sha]
                if exact:
                    selected.append((exact[0], wf))
                elif runs:
                    # Preserve the latest mismatched run so caller sees the explicit SHA mismatch.
                    selected.append((runs[0], wf))
                else:
                    selected.append((None, wf))
            return selected

        runs = self._list_runs(branch=branch, workflow=None, limit=20)
        exact = [r for r in runs if str(r.get("headSha") or r.get("head_sha") or "").strip() == head_sha]
        if exact:
            # Keep latest run per workflow name for this exact head_sha.
            seen_workflows: set[str] = set()
            for r in exact:
                wf_key = str(r.get("workflowName") or r.get("name") or r.get("databaseId") or "")
                if wf_key in seen_workflows:
                    continue
                seen_workflows.add(wf_key)
                selected.append((r, ""))
            return selected
        if runs:
            selected.append((runs[0], ""))
        return selected

    def get_status(
        self,
        *,
        branch: str,
        head_sha: str,
        workflows: Sequence[str] = (),
    ) -> list[CiCheckResult]:
        """Return current GitHub Actions check statuses without blocking."""
        results: list[CiCheckResult] = []
        for run_item, req_wf in self._select_runs(branch=branch, head_sha=head_sha, workflows=workflows):
            if run_item is None:
                results.append(
                    CiCheckResult(
                        provider=GITHUB_PROVIDER_NAME,
                        run_id="",
                        workflow_name=req_wf,
                        conclusion="missing",
                        head_sha="",
                        run_url="",
                        passed=False,
                        details={
                            "reason": "no_run_found",
                            "expected_head_sha": head_sha,
                            "sha_matched": False,
                            "requested_workflow": req_wf,
                        },
                    )
                )
            else:
                results.append(
                    self._build_check_result(
                        run_item,
                        expected_head_sha=head_sha,
                        requested_workflow=req_wf,
                    )
                )
        return results

    def trigger_or_watch(
        self,
        *,
        branch: str,
        head_sha: str,
        workflows: Sequence[str] = (),
        timeout_sec: int = 600,
        poll_interval_sec: int = 10,
    ) -> list[CiCheckResult]:
        """Watch in-progress GitHub Actions runs for `head_sha` and return verified results."""
        results: list[CiCheckResult] = []
        selected = self._select_runs(branch=branch, head_sha=head_sha, workflows=workflows)
        for run_item, req_wf in selected:
            if run_item is None:
                results.append(
                    CiCheckResult(
                        provider=GITHUB_PROVIDER_NAME,
                        run_id="",
                        workflow_name=req_wf,
                        conclusion="missing",
                        head_sha="",
                        run_url="",
                        passed=False,
                        details={
                            "reason": "no_run_found",
                            "expected_head_sha": head_sha,
                            "sha_matched": False,
                            "requested_workflow": req_wf,
                        },
                    )
                )
                continue

            run_id = str(run_item.get("databaseId") or run_item.get("id") or "").strip()
            run_head_sha = str(run_item.get("headSha") or run_item.get("head_sha") or "").strip()
            status = str(run_item.get("status") or "").strip().lower()

            # Only watch runs that actually correspond to our exact head_sha.
            if run_id and run_head_sha == head_sha and status in _IN_PROGRESS_RUN_STATUSES:
                watch_cmd = self._gh_cmd(
                    "run",
                    "watch",
                    run_id,
                    "--exit-status",
                    "--interval",
                    str(max(1, int(poll_interval_sec))),
                )
                watch_res = self._run(watch_cmd, timeout=timeout_sec)
                try:
                    run_item = self._view_run(run_id)
                except GitHubProviderError:
                    # Fallback to watch exit status if `gh run view` is unavailable.
                    updated = dict(run_item)
                    updated["status"] = "completed"
                    updated["conclusion"] = "success" if watch_res.returncode == 0 else "failure"
                    run_item = updated

            results.append(
                self._build_check_result(
                    run_item,
                    expected_head_sha=head_sha,
                    requested_workflow=req_wf,
                )
            )
        return results
