"""
Explicit Delivery Orchestration (`local-merge`, `pull-request`, `branch-only`),
Stacked PR Resolution, Stealth PR Rendering & PR Merge Synchronization.

Never silently invents a hidden delivery default: callers must supply an
explicit strategy via CLI, workflow stage definition, or project configuration.

Zero external dependencies — Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from agent_harness.providers.github_delivery import scrub_stealth_text, scrub_stealth_title

from .ports import (
    DeliveryProvider,
    DeliveryResult,
    HarnessError,
    TaskBoardProvider,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from .security import GitRunner, rev_parse, run_git

DELIVERY_STRATEGIES: tuple[str, ...] = ("local-merge", "pull-request", "branch-only")
MERGE_OWNERS: tuple[str, ...] = ("human", "harness", "auto")
DEPENDENT_POLICIES: tuple[str, ...] = ("wait_for_merge", "stacked_pr")
OPEN_PR_STATUSES: frozenset[str] = frozenset({TaskStatus.PR_OPEN.value, TaskStatus.AWAITING_REVIEW.value})


class DeliveryError(HarnessError):
    """Raised when delivery policy, preconditions, or execution fail."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details: Mapping[str, Any] = MappingProxyType(dict(details or {}))


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not raw:
        return MappingProxyType({})
    if isinstance(raw, MappingProxyType):
        return raw
    return MappingProxyType(dict(raw))


def _unfreeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_value(v) for v in value]
    return value


@dataclass(frozen=True)
class DeliveryPolicy:
    """Explicit, validated delivery policy for a task or workflow stage."""

    strategy: str
    merge_owner: str = "human"
    dependent_policy: str = "wait_for_merge"
    base_branch: str = "main"
    remote: str = "origin"
    stealth: bool = False
    draft: bool = False
    push: bool = True

    def __post_init__(self) -> None:
        strategy = (self.strategy or "").strip().lower()
        merge_owner = (self.merge_owner or "human").strip().lower()
        dependent_policy = (self.dependent_policy or "wait_for_merge").strip().lower()
        if strategy not in DELIVERY_STRATEGIES:
            raise DeliveryError(
                "INVALID_STRATEGY",
                f"Unsupported delivery strategy {self.strategy!r} (expected one of {DELIVERY_STRATEGIES})",
            )
        if merge_owner not in MERGE_OWNERS:
            raise DeliveryError(
                "INVALID_MERGE_OWNER",
                f"Unsupported merge_owner {self.merge_owner!r} (expected one of {MERGE_OWNERS})",
            )
        if dependent_policy not in DEPENDENT_POLICIES:
            raise DeliveryError(
                "INVALID_DEPENDENT_POLICY",
                f"Unsupported dependent_policy {self.dependent_policy!r} (expected one of {DEPENDENT_POLICIES})",
            )
        object.__setattr__(self, "strategy", strategy)
        object.__setattr__(self, "merge_owner", merge_owner)
        object.__setattr__(self, "dependent_policy", dependent_policy)
        object.__setattr__(self, "base_branch", (self.base_branch or "main").strip())
        object.__setattr__(self, "remote", (self.remote or "origin").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "merge_owner": self.merge_owner,
            "dependent_policy": self.dependent_policy,
            "base_branch": self.base_branch,
            "remote": self.remote,
            "stealth": self.stealth,
            "draft": self.draft,
            "push": self.push,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeliveryPolicy:
        return cls(
            strategy=str(data.get("strategy", "")),
            merge_owner=str(data.get("merge_owner", "human")),
            dependent_policy=str(data.get("dependent_policy", "wait_for_merge")),
            base_branch=str(data.get("base_branch", "main")),
            remote=str(data.get("remote", "origin")),
            stealth=bool(data.get("stealth", False)),
            draft=bool(data.get("draft", False)),
            push=bool(data.get("push", True)),
        )


@dataclass(frozen=True)
class DeliveryTransition:
    """State transition detected during `sync_deliveries` for a PR-delivered task."""

    task_id: str
    previous_status: str
    new_status: str
    merged: bool
    merge_commit: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    unlocked_dependents: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if self.pr_number is not None:
            object.__setattr__(self, "pr_number", int(self.pr_number))
        object.__setattr__(self, "unlocked_dependents", tuple(str(t) for t in self.unlocked_dependents))
        object.__setattr__(self, "details", _freeze_mapping(self.details))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "merged": self.merged,
            "merge_commit": self.merge_commit,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "unlocked_dependents": list(self.unlocked_dependents),
            "details": _unfreeze_value(self.details),
        }


def resolve_delivery_policy(
    *,
    strategy: str | None = None,
    workflow_delivery: Mapping[str, Any] | None = None,
    config_delivery: Mapping[str, Any] | None = None,
    merge_owner: str | None = None,
    dependent_policy: str | None = None,
    base_branch: str | None = None,
    remote: str | None = None,
    stealth: bool | None = None,
    draft: bool | None = None,
    push: bool | None = None,
) -> DeliveryPolicy:
    """
    Resolve an explicit `DeliveryPolicy` with strict precedence:
      explicit override > workflow stage `delivery` block > project config `delivery` block.

    Raises `DeliveryError("STRATEGY_REQUIRED", ...)` if no strategy was explicitly
    specified anywhere — never silently assumes a hidden default.
    """
    wf = dict(workflow_delivery or {})
    cfg = dict(config_delivery or {})

    resolved_strategy = (
        (strategy or "").strip()
        or str(wf.get("strategy") or "").strip()
        or str(cfg.get("strategy") or "").strip()
    )
    if not resolved_strategy:
        raise DeliveryError(
            "STRATEGY_REQUIRED",
            "Delivery strategy must be explicitly configured (local-merge, pull-request, or branch-only).",
        )

    resolved_owner = (
        (merge_owner or "").strip()
        or str(wf.get("merge_owner") or "").strip()
        or str(cfg.get("merge_owner") or "").strip()
        or "human"
    )
    resolved_dep_policy = (
        (dependent_policy or "").strip()
        or str(wf.get("dependent_policy") or "").strip()
        or str(cfg.get("dependent_policy") or "").strip()
        or "wait_for_merge"
    )
    resolved_base = (
        (base_branch or "").strip()
        or str(wf.get("base_branch") or "").strip()
        or str(cfg.get("base_branch") or "").strip()
        or "main"
    )
    resolved_remote = (
        (remote or "").strip()
        or str(wf.get("remote") or "").strip()
        or str(cfg.get("remote") or "").strip()
        or "origin"
    )
    resolved_stealth = (
        bool(stealth)
        if stealth is not None
        else bool(wf.get("stealth", cfg.get("stealth", False)))
    )
    resolved_draft = (
        bool(draft)
        if draft is not None
        else bool(wf.get("draft", cfg.get("draft", False)))
    )
    resolved_push = (
        bool(push)
        if push is not None
        else bool(wf.get("push", cfg.get("push", True)))
    )

    return DeliveryPolicy(
        strategy=resolved_strategy,
        merge_owner=resolved_owner,
        dependent_policy=resolved_dep_policy,
        base_branch=resolved_base,
        remote=resolved_remote,
        stealth=resolved_stealth,
        draft=resolved_draft,
        push=resolved_push,
    )


def dependency_satisfied(
    parent_status: TaskStatus | str,
    *,
    dependent_policy: str = "wait_for_merge",
) -> bool:
    """
    Return True when a parent task's status satisfies a dependent task under
    the configured `dependent_policy` (`wait_for_merge` vs `stacked_pr`).
    """
    policy = (dependent_policy or "wait_for_merge").strip().lower()
    if policy not in DEPENDENT_POLICIES:
        raise DeliveryError(
            "INVALID_DEPENDENT_POLICY",
            f"Unsupported dependent_policy {dependent_policy!r} (expected one of {DEPENDENT_POLICIES})",
        )
    status = TaskStatus.coerce(parent_status)
    if policy == "stacked_pr":
        return status in (
            TaskStatus.MERGED,
            TaskStatus.DONE,
            TaskStatus.DELIVERED,
            TaskStatus.PR_OPEN,
            TaskStatus.AWAITING_REVIEW,
            TaskStatus.VERIFIED,
        )
    return status.unlocks_dependents


def default_task_branch(task_id: str) -> str:
    return f"task/{task_id.lower()}"


def resolve_delivery_base_branch(
    task: TaskSpec,
    *,
    default_base: str = "main",
    explicit_base: str | None = None,
    dependent_policy: str = "wait_for_merge",
    tasks_by_id: Mapping[str, TaskSpec] | None = None,
    branch_resolver: Callable[[str], str] | None = None,
) -> tuple[str, bool]:
    """
    Resolve `(base_branch, is_stacked)` for PR delivery.

    - Explicit `--base` always wins.
    - When `dependent_policy == "stacked_pr"`, if the task has an unmerged parent
      dependency, targets the parent's task branch (`task/<parent>`).
    - Raises `DeliveryError("AMBIGUOUS_STACK_BASE", ...)` if multiple unmerged
      parents exist and no explicit base was given.
    """
    cleaned_default = (default_base or "main").strip()
    if explicit_base is not None and explicit_base.strip():
        chosen = explicit_base.strip()
        return chosen, chosen != cleaned_default

    policy = (dependent_policy or "wait_for_merge").strip().lower()
    if policy not in DEPENDENT_POLICIES:
        raise DeliveryError(
            "INVALID_DEPENDENT_POLICY",
            f"Unsupported dependent_policy {dependent_policy!r}",
        )

    if policy == "stacked_pr" and task.depends_on:
        resolver = branch_resolver or default_task_branch
        unmerged_parents: list[str] = []
        for parent_id in task.depends_on:
            parent = (tasks_by_id or {}).get(parent_id)
            if parent is None:
                unmerged_parents.append(parent_id)
            elif not parent.status.unlocks_dependents:
                unmerged_parents.append(parent_id)

        if len(unmerged_parents) == 1:
            return resolver(unmerged_parents[0]), True
        if len(unmerged_parents) > 1:
            raise DeliveryError(
                "AMBIGUOUS_STACK_BASE",
                f"Task {task.id} has multiple unmerged parent dependencies ({', '.join(unmerged_parents)}); "
                "specify an explicit base branch.",
                details={"unmerged_parents": unmerged_parents},
            )

    return cleaned_default, False


def render_pr_body(
    task: TaskSpec,
    *,
    summary: str = "",
    receipt: VerificationReceipt | Mapping[str, Any] | None = None,
    ci_evidence: Mapping[str, Any] | None = None,
    cross_repo_links: Sequence[str] = (),
    base_branch: str = "main",
    stacked: bool = False,
    stealth: bool = False,
    extra_trailers: Sequence[str] = (),
) -> str:
    """
    Render a clean Pull Request description with DoD checklist, verification
    evidence, and optional cross-repo links.

    When `stealth=True`, omits ALL `Harness-*` trailers and harness branding
    and scrubs any residual harness strings from the rendered markdown.
    """
    sections: list[str] = []

    summary_text = (summary or task.body or task.title).strip()
    sections.append(f"## Summary\n\n{summary_text}")

    if stacked:
        sections.append(f"## Stack Base\n\nStacked on top of `{base_branch}`.")

    if task.dod:
        dod_lines = "\n".join(f"- [x] {item}" for item in task.dod)
        sections.append(f"## Definition of Done\n\n{dod_lines}")

    receipt_dict: Mapping[str, Any] = {}
    if isinstance(receipt, VerificationReceipt):
        receipt_dict = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        receipt_dict = dict(receipt)

    effective_ci: Mapping[str, Any] = {}
    if ci_evidence:
        effective_ci = dict(ci_evidence)
    elif isinstance(receipt_dict.get("ci_evidence"), Mapping) and receipt_dict["ci_evidence"]:
        effective_ci = dict(receipt_dict["ci_evidence"])

    ver_lines: list[str] = []
    commands = receipt_dict.get("commands") or ()
    exit_codes = receipt_dict.get("exit_codes") or ()
    if commands:
        for idx, cmd in enumerate(commands):
            code = exit_codes[idx] if idx < len(exit_codes) else 0
            status_mark = "PASS" if code == 0 else f"FAIL (exit {code})"
            ver_lines.append(f"- `{cmd}` — {status_mark}")
    elif receipt_dict.get("passed") is True:
        ver_lines.append("- Automated verification checks passed.")

    if effective_ci:
        runs = effective_ci.get("runs") or ()
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            wf_name = str(run.get("workflow_name") or run.get("run_id") or "CI")
            concl = str(run.get("conclusion") or "unknown")
            run_url = str(run.get("run_url") or "")
            label = f"[{wf_name}]({run_url})" if run_url else wf_name
            ver_lines.append(f"- CI {label}: `{concl}`")

    if ver_lines:
        sections.append("## Verification\n\n" + "\n".join(ver_lines))

    links = [str(link).strip() for link in cross_repo_links if str(link).strip()]
    if links:
        link_lines = "\n".join(f"- {link}" for link in links)
        sections.append(f"## Related Pull Requests\n\n{link_lines}")

    if not stealth:
        trailers: list[str] = [f"Harness-Task: {task.id}"]
        if task.capability:
            trailers.append(f"Harness-Capability: {task.capability}")
        tree_sha = str(receipt_dict.get("tree_sha") or "").strip()
        if tree_sha:
            trailers.append(f"Harness-Verified-Tree: {tree_sha}")
        hmac_sig = str(receipt_dict.get("hmac_sha256") or receipt_dict.get("hmac") or "").strip()
        if hmac_sig:
            trailers.append(f"Harness-Receipt-HMAC: {hmac_sig}")
        for extra in extra_trailers:
            cleaned = str(extra).strip()
            if cleaned:
                trailers.append(cleaned)
        sections.append("---\n\n" + "\n".join(trailers))

    rendered = "\n\n".join(sections).strip()
    if stealth:
        return scrub_stealth_text(rendered)
    return rendered


def _local_merge_task(
    task: TaskSpec,
    *,
    policy: DeliveryPolicy,
    branch: str,
    repo_root: pathlib.Path,
    target_branch: str,
    receipt: VerificationReceipt | Mapping[str, Any] | None,
    extra_trailers: Sequence[str],
    dry_run: bool,
    git_runner: GitRunner,
) -> DeliveryResult:
    receipt_dict: Mapping[str, Any] = (
        receipt.to_dict() if isinstance(receipt, VerificationReceipt) else dict(receipt or {})
    )
    message = f"Merge {branch}: {task.title}"
    if not policy.stealth:
        trailers: list[str] = [f"Harness-Task: {task.id}"]
        if task.capability:
            trailers.append(f"Harness-Capability: {task.capability}")
        if receipt_dict.get("tree_sha"):
            trailers.append(f"Harness-Verified-Tree: {receipt_dict['tree_sha']}")
        hmac_val = receipt_dict.get("hmac_sha256") or receipt_dict.get("hmac")
        if hmac_val:
            trailers.append(f"Harness-Receipt-HMAC: {hmac_val}")
        trailers.extend(str(t).strip() for t in extra_trailers if str(t).strip())
        message = f"{message}\n\n" + "\n".join(trailers)
    elif extra_trailers:
        clean_extras = [str(t).strip() for t in extra_trailers if str(t).strip() and not str(t).strip().lower().startswith("harness-")]
        if clean_extras:
            message = f"{message}\n\n" + "\n".join(clean_extras)

    cur_res = git_runner(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    if cur_res.returncode != 0:
        raise DeliveryError("GIT_ERROR", f"Failed to inspect current branch: {cur_res.stderr.strip()}")
    cur_branch = cur_res.stdout.strip()
    if cur_branch != target_branch:
        raise DeliveryError(
            "WRONG_BASE_BRANCH",
            f"Repository {repo_root} is on '{cur_branch}', expected '{target_branch}' for local-merge",
        )

    if dry_run:
        return DeliveryResult(
            strategy="local-merge",
            task_id=task.id,
            branch=branch,
            merged=False,
            status="dry_run",
            details={
                "into": target_branch,
                "message": message,
                "stealth": policy.stealth,
            },
        )

    merge_res = git_runner(repo_root, "merge", "--no-ff", "-m", message, branch)
    if merge_res.returncode != 0:
        git_runner(repo_root, "merge", "--abort")
        raise DeliveryError(
            "MERGE_FAILED",
            f"Local merge of '{branch}' into '{target_branch}' failed: "
            f"{merge_res.stderr.strip() or merge_res.stdout.strip()}",
        )
    merge_commit = rev_parse(repo_root, "HEAD", git=git_runner)
    return DeliveryResult(
        strategy="local-merge",
        task_id=task.id,
        branch=branch,
        merged=True,
        merge_commit=merge_commit,
        status=TaskStatus.MERGED.value,
        details={
            "into": target_branch,
            "message": message,
            "stealth": policy.stealth,
        },
    )


def deliver_task(
    task: TaskSpec,
    *,
    policy: DeliveryPolicy,
    branch: str,
    repo_root: pathlib.Path | str,
    delivery_provider: DeliveryProvider | None = None,
    receipt: VerificationReceipt | Mapping[str, Any] | None = None,
    ci_evidence: Mapping[str, Any] | None = None,
    summary: str = "",
    title: str = "",
    body: str | None = None,
    cross_repo_links: Sequence[str] = (),
    tasks_by_id: Mapping[str, TaskSpec] | None = None,
    explicit_base: str | None = None,
    extra_trailers: Sequence[str] = (),
    dry_run: bool = False,
    git_runner: GitRunner = run_git,
) -> DeliveryResult:
    """
    Deliver a verified task branch using an explicit `DeliveryPolicy`:
      - `local-merge`: local `--no-ff` merge into target branch.
      - `pull-request`: pushes branch (if enabled), renders stealth-clean PR body,
        resolves stacked base branch if `dependent_policy == "stacked_pr"`, and
        delegates PR creation/update to `delivery_provider`.
      - `branch-only`: pushes branch to remote (if enabled) and returns `delivered`.
    """
    root_path = pathlib.Path(repo_root).resolve()

    if policy.strategy == "local-merge":
        target_branch = (explicit_base or policy.base_branch or "main").strip()
        return _local_merge_task(
            task,
            policy=policy,
            branch=branch,
            repo_root=root_path,
            target_branch=target_branch,
            receipt=receipt,
            extra_trailers=extra_trailers,
            dry_run=dry_run,
            git_runner=git_runner,
        )

    if policy.strategy == "branch-only":
        if dry_run:
            return DeliveryResult(
                strategy="branch-only",
                task_id=task.id,
                branch=branch,
                merged=False,
                status="dry_run",
                details={"remote": policy.remote, "push": policy.push},
            )
        if policy.push:
            push_res = git_runner(root_path, "push", "-u", policy.remote, branch)
            if push_res.returncode != 0:
                raise DeliveryError(
                    "PUSH_FAILED",
                    f"Failed to push branch '{branch}' to '{policy.remote}': "
                    f"{push_res.stderr.strip() or push_res.stdout.strip()}",
                )
        return DeliveryResult(
            strategy="branch-only",
            task_id=task.id,
            branch=branch,
            merged=False,
            status=TaskStatus.DELIVERED.value,
            details={"remote": policy.remote, "pushed": policy.push},
        )

    # pull-request strategy
    if delivery_provider is None:
        raise DeliveryError(
            "DELIVERY_PROVIDER_REQUIRED",
            "Delivery strategy 'pull-request' requires a configured DeliveryProvider",
        )

    resolved_base, is_stacked = resolve_delivery_base_branch(
        task,
        default_base=policy.base_branch,
        explicit_base=explicit_base,
        dependent_policy=policy.dependent_policy,
        tasks_by_id=tasks_by_id,
    )

    if body is None:
        pr_body = render_pr_body(
            task,
            summary=summary,
            receipt=receipt,
            ci_evidence=ci_evidence,
            cross_repo_links=cross_repo_links,
            base_branch=resolved_base,
            stacked=is_stacked,
            stealth=policy.stealth,
            extra_trailers=extra_trailers,
        )
    else:
        pr_body = scrub_stealth_text(body) if policy.stealth else body

    raw_title = title.strip() if title else (task.title if policy.stealth else f"{task.id}: {task.title}")
    pr_title = scrub_stealth_title(raw_title, fallback=task.title) if policy.stealth else raw_title

    if policy.push and not dry_run:
        push_res = git_runner(root_path, "push", "-u", policy.remote, branch)
        if push_res.returncode != 0:
            raise DeliveryError(
                "PUSH_FAILED",
                f"Failed to push branch '{branch}' to '{policy.remote}': "
                f"{push_res.stderr.strip() or push_res.stdout.strip()}",
            )

    return delivery_provider.deliver(
        task,
        branch=branch,
        base_branch=resolved_base,
        title=pr_title,
        body=pr_body,
        strategy="pull-request",
        merge_owner=policy.merge_owner,
        stealth=policy.stealth,
        dry_run=dry_run,
        metadata={
            "stacked": is_stacked,
            "dependent_policy": policy.dependent_policy,
            "draft": policy.draft,
            "push": False,
            "remote": policy.remote,
        },
    )


def _has_open_pr(task: TaskSpec) -> bool:
    if task.status in (TaskStatus.PR_OPEN, TaskStatus.AWAITING_REVIEW):
        return True
    if task.delivery_status in OPEN_PR_STATUSES and not task.status.is_terminal:
        return True
    if (task.pr_number is not None or bool(task.pr_url)) and not task.status.is_terminal:
        return True
    return False


def sync_deliveries(
    tasks: Sequence[TaskSpec],
    *,
    delivery_provider: DeliveryProvider,
    branch_resolver: Callable[[TaskSpec], str] | None = None,
    board: TaskBoardProvider | None = None,
    include_unchanged: bool = False,
) -> list[DeliveryTransition]:
    """
    Synchronize open PR-delivered tasks against `delivery_provider`.

    Detects PR merges (`pr_open` / `awaiting_review` -> `merged`), computes newly
    unlocked dependent tasks, optionally updates `board`, and returns structured
    `DeliveryTransition` records.
    """
    effective_statuses: dict[str, TaskStatus] = {t.id: t.status for t in tasks}
    pending_results: list[tuple[TaskSpec, str, str, DeliveryResult]] = []

    for task in tasks:
        if not _has_open_pr(task):
            continue
        branch = branch_resolver(task) if branch_resolver is not None else default_task_branch(task.id)
        prev_status = (
            task.status.value
            if task.status in (TaskStatus.PR_OPEN, TaskStatus.AWAITING_REVIEW)
            else (task.delivery_status or task.status.value)
        )
        remote_result = delivery_provider.sync_status(
            task,
            branch=branch,
            pr_number=task.pr_number,
            pr_url=task.pr_url,
        )
        if remote_result.merged or remote_result.status == TaskStatus.MERGED.value:
            new_status = TaskStatus.MERGED.value
            effective_statuses[task.id] = TaskStatus.MERGED
        elif remote_result.status in ("closed", TaskStatus.PR_OPEN.value, TaskStatus.AWAITING_REVIEW.value):
            new_status = remote_result.status
            if new_status in (TaskStatus.PR_OPEN.value, TaskStatus.AWAITING_REVIEW.value):
                effective_statuses[task.id] = TaskStatus.coerce(new_status)
        else:
            new_status = prev_status

        pending_results.append((task, prev_status, new_status, remote_result))

    transitions: list[DeliveryTransition] = []
    for task, prev_status, new_status, remote_result in pending_results:
        changed = new_status != prev_status
        merged = bool(remote_result.merged or new_status == TaskStatus.MERGED.value)

        if not changed and not merged and not include_unchanged:
            continue

        unlocked: list[str] = []
        if merged:
            for candidate in tasks:
                if task.id not in candidate.depends_on:
                    continue
                if candidate.status != TaskStatus.PENDING:
                    continue
                if all(
                    effective_statuses.get(dep_id, TaskStatus.PENDING).unlocks_dependents
                    for dep_id in candidate.depends_on
                ):
                    unlocked.append(candidate.id)
            if board is not None:
                board.update_status(
                    task.id,
                    TaskStatus.MERGED,
                    merge_commit=remote_result.merge_commit or None,
                )

        transitions.append(
            DeliveryTransition(
                task_id=task.id,
                previous_status=prev_status,
                new_status=new_status,
                merged=merged,
                merge_commit=remote_result.merge_commit,
                pr_number=remote_result.pr_number if remote_result.pr_number is not None else task.pr_number,
                pr_url=remote_result.pr_url or task.pr_url,
                unlocked_dependents=tuple(unlocked),
                details=remote_result.details,
            )
        )

    return transitions
