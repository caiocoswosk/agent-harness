"""
Hybrid & CI Verification Orchestration Engine (`local`, `ci`, `hybrid`).

Orchestrates local command execution and external CI workflow verification
through the `CiProvider` Protocol while strictly binding CI evidence to the
exact local `head_sha` and `tree_sha` for HMAC receipt signing.

Zero external dependencies — Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import pathlib
import subprocess
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from .ports import CiCheckResult, CiProvider, HarnessError, TaskSpec
from .security import GitRunner, head_and_tree, run_git, uncommitted_changes

VERIFICATION_MODES: tuple[str, ...] = ("local", "ci", "hybrid")
DEFAULT_VERIFICATION_MODE = "local"
_TAIL_CHARS = 4000

ShellCommandRunner = Callable[..., subprocess.CompletedProcess[str]]


class CiVerificationError(HarnessError):
    """Raised when verification configuration or preconditions fail."""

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


def _tail(text: str | None, limit: int = _TAIL_CHARS) -> str:
    if not text:
        return ""
    return text[-limit:]


def _default_shell_runner(
    command: str,
    *,
    cwd: pathlib.Path | str,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        shell=True,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@dataclass(frozen=True)
class LocalCommandResult:
    """Structured result of a single local verification command."""

    command: str
    exit_code: int
    stdout_tail: str = ""
    stderr_tail: str = ""
    duration_ms: int = 0
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LocalCommandResult:
        return cls(
            command=str(data["command"]),
            exit_code=int(data["exit_code"]),
            stdout_tail=str(data.get("stdout_tail", "")),
            stderr_tail=str(data.get("stderr_tail", "")),
            duration_ms=int(data.get("duration_ms", 0)),
            timed_out=bool(data.get("timed_out", False)),
        )


@dataclass(frozen=True)
class HybridVerifyResult:
    """Combined outcome of `local`, `ci`, or `hybrid` task verification."""

    mode: str
    passed: bool
    local_passed: bool
    ci_passed: bool
    head_sha: str
    tree_sha: str
    local_results: tuple[LocalCommandResult, ...] = ()
    ci_results: tuple[CiCheckResult, ...] = ()
    ci_evidence: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    errors: tuple[str, ...] = ()
    summary: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_results", tuple(self.local_results))
        object.__setattr__(self, "ci_results", tuple(self.ci_results))
        object.__setattr__(self, "ci_evidence", _freeze_mapping(self.ci_evidence))
        object.__setattr__(self, "errors", tuple(str(e) for e in self.errors))

    @property
    def commands(self) -> tuple[str, ...]:
        return tuple(r.command for r in self.local_results)

    @property
    def exit_codes(self) -> tuple[int, ...]:
        return tuple(r.exit_code for r in self.local_results)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "passed": self.passed,
            "local_passed": self.local_passed,
            "ci_passed": self.ci_passed,
            "head_sha": self.head_sha,
            "tree_sha": self.tree_sha,
            "local_results": [r.to_dict() for r in self.local_results],
            "ci_results": [r.to_dict() for r in self.ci_results],
            "errors": list(self.errors),
            "summary": self.summary,
        }
        if self.ci_evidence:
            payload["ci_evidence"] = _unfreeze_value(self.ci_evidence)
        return payload


def build_ci_evidence(
    ci_results: Sequence[CiCheckResult],
    *,
    expected_head_sha: str,
    branch: str = "",
    mode: str = "ci",
    workflows: Sequence[str] = (),
) -> dict[str, Any]:
    """
    Build a deterministic, JSON-serializable `ci_evidence` block ready for
    embedding and HMAC signing inside a `VerificationReceipt`.

    Strictly enforces:
      - At least one CI run exists.
      - Every CI run's `head_sha` matches `expected_head_sha`.
      - Every CI run has `passed is True` and `conclusion == "success"`.
      - Every requested workflow (when specified) has a matching passing run.
    """
    errors: list[str] = []
    sha_verified = bool(ci_results) and bool(expected_head_sha)
    all_passed = bool(ci_results)
    runs_payload: list[dict[str, Any]] = []
    providers: list[str] = []

    if not expected_head_sha:
        errors.append("MISSING_HEAD_SHA: expected local head_sha is empty")
        sha_verified = False
        all_passed = False

    if not ci_results:
        errors.append("NO_CI_RUNS: no CI runs were returned for verification")
        sha_verified = False
        all_passed = False

    for check in ci_results:
        if check.provider and check.provider not in providers:
            providers.append(check.provider)

        run_sha_matches = bool(expected_head_sha) and check.head_sha == expected_head_sha
        conclusion_ok = check.conclusion.strip().lower() == "success"
        run_passed = bool(check.passed) and run_sha_matches and conclusion_ok

        if not run_sha_matches:
            sha_verified = False
            all_passed = False
            actual_disp = check.head_sha[:12] if check.head_sha else "<empty>"
            expected_disp = expected_head_sha[:12] if expected_head_sha else "<empty>"
            errors.append(
                f"HEAD_SHA_MISMATCH: CI workflow '{check.workflow_name or check.run_id}' "
                f"ran on {actual_disp}, expected {expected_disp}"
            )
        elif not run_passed:
            all_passed = False
            errors.append(
                f"CI_CHECK_FAILED: CI workflow '{check.workflow_name or check.run_id}' "
                f"finished with conclusion '{check.conclusion}'"
            )

        runs_payload.append(
            {
                "provider": check.provider,
                "run_id": check.run_id,
                "workflow_name": check.workflow_name,
                "conclusion": check.conclusion,
                "head_sha": check.head_sha,
                "run_url": check.run_url,
                "passed": run_passed,
            }
        )

    requested_workflows = [str(wf).strip() for wf in workflows if str(wf).strip()]
    if requested_workflows:
        matched_names = set()
        for check in ci_results:
            req_wf = str(check.details.get("requested_workflow") or "").strip()
            if req_wf:
                matched_names.add(req_wf)
            if check.workflow_name:
                matched_names.add(check.workflow_name)
        for wf in requested_workflows:
            if wf not in matched_names:
                all_passed = False
                errors.append(f"MISSING_CI_WORKFLOW: required workflow '{wf}' had no check result")

    passed = bool(ci_results) and sha_verified and all_passed and not errors
    primary_provider = providers[0] if providers else "unknown"

    return {
        "mode": mode,
        "provider": primary_provider,
        "branch": branch,
        "head_sha": expected_head_sha,
        "sha_verified": sha_verified,
        "passed": passed,
        "workflows": requested_workflows,
        "runs": runs_payload,
        "errors": errors,
    }


def validate_ci_evidence(
    ci_evidence: Mapping[str, Any] | None,
    *,
    expected_head_sha: str,
    require_passed: bool = True,
) -> list[str]:
    """
    Validate a `ci_evidence` dictionary against `expected_head_sha`.

    Returns a list of rejection reason strings (empty list == valid).
    """
    if not ci_evidence:
        return ["CI_EVIDENCE_MISSING: ci_evidence block is empty"]

    problems: list[str] = []
    ev_head = str(ci_evidence.get("head_sha") or "").strip()
    if ev_head != expected_head_sha:
        problems.append(
            f"CI_HEAD_SHA_MISMATCH: ci_evidence bound to {ev_head[:12] or '<empty>'}, "
            f"expected {expected_head_sha[:12]}"
        )
    if require_passed and not bool(ci_evidence.get("passed", False)):
        problems.append("CI_NOT_PASSED: ci_evidence reports verification did not pass")
    if require_passed and not bool(ci_evidence.get("sha_verified", False)):
        problems.append("CI_SHA_UNVERIFIED: ci_evidence did not verify head_sha across CI runs")

    runs = ci_evidence.get("runs")
    if not isinstance(runs, list) or not runs:
        problems.append("CI_RUNS_EMPTY: ci_evidence contains no CI runs")
        return problems

    for run in runs:
        if not isinstance(run, Mapping):
            problems.append("CI_RUN_MALFORMED: run entry is not a mapping")
            continue
        run_sha = str(run.get("head_sha") or "").strip()
        if run_sha != expected_head_sha:
            problems.append(
                f"CI_RUN_HEAD_SHA_MISMATCH: run '{run.get('workflow_name') or run.get('run_id')}' "
                f"has head_sha {run_sha[:12] or '<empty>'}, expected {expected_head_sha[:12]}"
            )
        if require_passed and not bool(run.get("passed", False)):
            problems.append(
                f"CI_RUN_FAILED: run '{run.get('workflow_name') or run.get('run_id')}' "
                f"conclusion={run.get('conclusion')!r}"
            )
    return problems


def resolve_verification_config(
    workflow: Any = None,
    *,
    explicit_mode: str | None = None,
    explicit_local_commands: Sequence[str] | None = None,
    explicit_ci_workflows: Sequence[str] | None = None,
    task: TaskSpec | None = None,
) -> dict[str, Any]:
    """
    Resolve effective verification configuration from explicit overrides, workflow
    verification stage config, and task `verify_commands`.
    """
    wf_ver: Mapping[str, Any] = {}
    if isinstance(workflow, Mapping):
        if "verification" in workflow and isinstance(workflow["verification"], Mapping):
            wf_ver = workflow["verification"]
        elif "mode" in workflow or "ci_workflows" in workflow or "local_commands" in workflow:
            wf_ver = workflow
    elif workflow is not None and hasattr(workflow, "stages"):
        for stage in getattr(workflow, "stages", ()):
            ver = getattr(stage, "verification", None)
            if isinstance(ver, Mapping) and ver:
                wf_ver = ver
                break

    mode = (explicit_mode or str(wf_ver.get("mode") or "") or DEFAULT_VERIFICATION_MODE).strip().lower()
    if mode not in VERIFICATION_MODES:
        raise CiVerificationError(
            "INVALID_MODE",
            f"Unsupported verification mode {mode!r} (expected one of {VERIFICATION_MODES})",
        )

    if explicit_local_commands is not None:
        local_cmds = [str(c) for c in explicit_local_commands if str(c).strip()]
    elif wf_ver.get("local_commands"):
        local_cmds = [str(c) for c in wf_ver["local_commands"] if str(c).strip()]
    elif wf_ver.get("commands"):
        local_cmds = [str(c) for c in wf_ver["commands"] if str(c).strip()]
    elif task is not None and task.verify_commands:
        local_cmds = list(task.verify_commands)
    else:
        local_cmds = []

    if explicit_ci_workflows is not None:
        ci_wfs = [str(w) for w in explicit_ci_workflows if str(w).strip()]
    elif wf_ver.get("ci_workflows"):
        ci_wfs = [str(w) for w in wf_ver["ci_workflows"] if str(w).strip()]
    elif wf_ver.get("workflows"):
        ci_wfs = [str(w) for w in wf_ver["workflows"] if str(w).strip()]
    else:
        ci_wfs = []

    return {
        "mode": mode,
        "local_commands": local_cmds,
        "ci_workflows": ci_wfs,
    }


def _run_local_commands(
    commands: Sequence[str],
    *,
    worktree: pathlib.Path,
    cmd_timeout: int,
    keep_going: bool,
    command_runner: ShellCommandRunner | None,
) -> tuple[list[LocalCommandResult], bool, list[str]]:
    runner = command_runner or _default_shell_runner
    results: list[LocalCommandResult] = []
    errors: list[str] = []

    if not commands:
        errors.append("NO_LOCAL_COMMANDS: no local verification commands were configured")
        return results, False, errors

    all_passed = True
    for cmd in commands:
        started = time.monotonic()
        try:
            proc = runner(cmd, cwd=worktree, timeout=cmd_timeout)
            duration_ms = int((time.monotonic() - started) * 1000)
            entry = LocalCommandResult(
                command=cmd,
                exit_code=int(proc.returncode),
                stdout_tail=_tail(proc.stdout),
                stderr_tail=_tail(proc.stderr),
                duration_ms=duration_ms,
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            stdout_txt = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr_txt = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            entry = LocalCommandResult(
                command=cmd,
                exit_code=124,
                stdout_tail=_tail(stdout_txt),
                stderr_tail=_tail(stderr_txt or f"Command timed out after {cmd_timeout}s"),
                duration_ms=duration_ms,
                timed_out=True,
            )
        results.append(entry)
        if entry.exit_code != 0:
            all_passed = False
            errors.append(f"LOCAL_COMMAND_FAILED: '{cmd}' exited with code {entry.exit_code}")
            if not keep_going:
                break

    return results, all_passed, errors


def _current_branch(worktree: pathlib.Path, *, git_runner: GitRunner) -> str:
    res = git_runner(worktree, "rev-parse", "--abbrev-ref", "HEAD")
    if res.returncode != 0:
        raise CiVerificationError(
            "GIT_ERROR",
            f"Failed to determine current branch in {worktree}: {res.stderr.strip()}",
        )
    return res.stdout.strip()


def verify_task_with_mode(
    *,
    mode: str = DEFAULT_VERIFICATION_MODE,
    worktree: pathlib.Path | str,
    branch: str = "",
    local_commands: Sequence[str] = (),
    ci_workflows: Sequence[str] = (),
    ci_provider: CiProvider | None = None,
    push_before_ci: bool = False,
    remote: str = "origin",
    require_clean_worktree: bool = True,
    cmd_timeout: int = 300,
    ci_timeout_sec: int = 600,
    poll_interval_sec: int = 10,
    keep_going: bool = False,
    command_runner: ShellCommandRunner | None = None,
    git_runner: GitRunner = run_git,
) -> HybridVerifyResult:
    """
    Verify a task worktree in `local`, `ci`, or `hybrid` mode.

    - `local`: runs `local_commands` and returns an empty `ci_evidence` dict
      (preserving byte-identical legacy receipt HMAC behavior).
    - `ci`: ensures clean worktree (when `require_clean_worktree=True`), pushes
      if `push_before_ci=True`, watches/checks CI runs via `ci_provider`,
      strictly enforces `ci_result.head_sha == local_head_sha` and `passed == True`,
      and returns structured `ci_evidence` ready for HMAC signing.
    - `hybrid`: runs `local_commands` first and ONLY invokes CI if local
      commands pass, returning both `local_results` and verified `ci_evidence`
      bound to the exact same `head_sha`.
    """
    norm_mode = (mode or DEFAULT_VERIFICATION_MODE).strip().lower()
    if norm_mode not in VERIFICATION_MODES:
        raise CiVerificationError(
            "INVALID_MODE",
            f"Unsupported verification mode {mode!r} (expected one of {VERIFICATION_MODES})",
        )

    wt_path = pathlib.Path(worktree).resolve()
    local_head_sha, local_tree_sha = head_and_tree(wt_path, git=git_runner)

    # 1. Pure local verification
    if norm_mode == "local":
        local_results, local_passed, errors = _run_local_commands(
            local_commands,
            worktree=wt_path,
            cmd_timeout=cmd_timeout,
            keep_going=keep_going,
            command_runner=command_runner,
        )
        summary = (
            f"Local verification passed ({len(local_results)} command(s))."
            if local_passed
            else f"Local verification failed: {'; '.join(errors)}"
        )
        return HybridVerifyResult(
            mode="local",
            passed=local_passed,
            local_passed=local_passed,
            ci_passed=True,
            head_sha=local_head_sha,
            tree_sha=local_tree_sha,
            local_results=tuple(local_results),
            ci_results=(),
            ci_evidence={},
            errors=tuple(errors),
            summary=summary,
        )

    # 2. Hybrid mode: run local checks BEFORE touching remote or CI
    local_results: list[LocalCommandResult] = []
    local_passed = True
    errors: list[str] = []

    if norm_mode == "hybrid":
        local_results, local_passed, local_errors = _run_local_commands(
            local_commands,
            worktree=wt_path,
            cmd_timeout=cmd_timeout,
            keep_going=keep_going,
            command_runner=command_runner,
        )
        errors.extend(local_errors)
        if not local_passed:
            return HybridVerifyResult(
                mode="hybrid",
                passed=False,
                local_passed=False,
                ci_passed=False,
                head_sha=local_head_sha,
                tree_sha=local_tree_sha,
                local_results=tuple(local_results),
                ci_results=(),
                ci_evidence={
                    "mode": "hybrid",
                    "branch": branch,
                    "head_sha": local_head_sha,
                    "sha_verified": False,
                    "passed": False,
                    "skipped": True,
                    "reason": "local_verification_failed",
                    "workflows": list(ci_workflows),
                    "runs": [],
                    "errors": list(errors),
                },
                errors=tuple(errors),
                summary=f"Hybrid verification aborted before CI because local checks failed: {'; '.join(errors)}",
            )

    # 3. CI phase (`ci` or `hybrid` after local passed)
    if ci_provider is None:
        raise CiVerificationError(
            "CI_PROVIDER_REQUIRED",
            f"Verification mode '{norm_mode}' requires a configured CiProvider",
        )

    if require_clean_worktree:
        dirty = uncommitted_changes(wt_path, git=git_runner)
        if dirty:
            raise CiVerificationError(
                "DIRTY_WORKTREE",
                "Worktree has uncommitted changes; commit everything before CI verification",
                details={"uncommitted": dirty},
            )

    resolved_branch = branch.strip() if branch else _current_branch(wt_path, git_runner=git_runner)

    if push_before_ci:
        push_res = git_runner(wt_path, "push", "-u", remote, resolved_branch)
        if push_res.returncode != 0:
            raise CiVerificationError(
                "PUSH_FAILED",
                f"Failed to push branch '{resolved_branch}' to '{remote}': "
                f"{push_res.stderr.strip() or push_res.stdout.strip()}",
            )

    # Re-read HEAD/tree right before CI query to guarantee exact commit binding.
    local_head_sha, local_tree_sha = head_and_tree(wt_path, git=git_runner)

    ci_results = list(
        ci_provider.trigger_or_watch(
            branch=resolved_branch,
            head_sha=local_head_sha,
            workflows=ci_workflows,
            timeout_sec=ci_timeout_sec,
            poll_interval_sec=poll_interval_sec,
        )
    )
    ci_evidence = build_ci_evidence(
        ci_results,
        expected_head_sha=local_head_sha,
        branch=resolved_branch,
        mode=norm_mode,
        workflows=ci_workflows,
    )
    ci_passed = bool(ci_evidence["passed"])
    errors.extend(ci_evidence.get("errors", []))
    overall_passed = local_passed and ci_passed

    if overall_passed:
        summary = (
            f"Hybrid verification passed ({len(local_results)} local, {len(ci_results)} CI run(s)) "
            f"for {local_head_sha[:12]}."
            if norm_mode == "hybrid"
            else f"CI verification passed ({len(ci_results)} CI run(s)) for {local_head_sha[:12]}."
        )
    else:
        summary = f"{norm_mode.capitalize()} verification failed: {'; '.join(errors)}"

    return HybridVerifyResult(
        mode=norm_mode,
        passed=overall_passed,
        local_passed=local_passed,
        ci_passed=ci_passed,
        head_sha=local_head_sha,
        tree_sha=local_tree_sha,
        local_results=tuple(local_results),
        ci_results=tuple(ci_results),
        ci_evidence=ci_evidence,
        errors=tuple(errors),
        summary=summary,
    )
