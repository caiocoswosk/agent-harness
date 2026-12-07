"""
Security Gates for Harness v2 (T46).

1. Strict Git boundary verification: BOTH committed changes on the task branch
   (`git diff --name-only <merge-base>..HEAD`) and uncommitted working-tree
   changes (`git status --porcelain -uall`) are checked against `owned_paths`.
2. Tree-bound HMAC-SHA256 receipts: receipts embed `head_sha` + `tree_sha` and
   are signed with a 0600 secret stored in `<git-common-dir>/harness/secret`
   (outside task worktrees). `complete`/`merge` reject receipts whose HEAD/tree
   moved after `verify`. Orchestrator privilege tokens (`merge`, `unblock`,
   `fail --force`) are signed with the same secret.
3. Single-pass Git audit: exactly ONE `git log --first-parent --name-only`
   invocation detects direct guarded commits, spoofed merge subjects,
   Harness-Task trailer / merge_commit mismatches, merged diff ownership
   violations and short (< 7 hex chars) exemption prefixes.

Python 3 stdlib only.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import stat
import subprocess
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from .glob_match import normalize_pattern, path_matches_any
from .ports import AuditFinding, HarnessError, VerificationReceipt

GitRunner = Callable[..., subprocess.CompletedProcess]

SECRET_DIR_NAME = "harness"
SECRET_FILE_NAME = "secret"
SECRET_BYTES = 32
MIN_EXEMPTION_PREFIX = 7
PRIVILEGED_ACTIONS = frozenset({"merge", "unblock", "fail_force"})
DEFAULT_IGNORED_PATTERNS: tuple[str, ...] = (".worktrees/**",)
DEFAULT_NOTES_REF = "refs/notes/agent-harness"
TRAILER_MODES: tuple[str, ...] = ("commit", "git-notes", "external-ledger")
ENFORCEMENT_MODES: tuple[str, ...] = ("advisory", "scoped", "strict")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_MERGE_SUBJECT_RE = re.compile(r"^Merge (?:branch ')?task/([a-z0-9][a-z0-9._-]*)\b", re.IGNORECASE)
_REC_SEP = "\x1e"
_FIELD_SEP = "\x1f"


class SecurityViolation(HarnessError):
    """Raised when a security gate rejects an operation."""

    def __init__(self, code: str, message: str, paths: Sequence[str] = ()) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.paths = tuple(paths)


# ---------------------------------------------------------------------------
# Git primitives
# ---------------------------------------------------------------------------


def run_git(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess:
    """Run git with deterministic, unquoted path output."""
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def _git_ok(git: GitRunner, cwd: pathlib.Path | str, *args: str) -> str:
    res = git(cwd, *args)
    if res.returncode != 0:
        raise SecurityViolation("GIT_ERROR", f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


def rev_parse(cwd: pathlib.Path | str, rev: str, *, git: GitRunner = run_git) -> str:
    return _git_ok(git, cwd, "rev-parse", "--verify", "--quiet", rev).strip()


def head_and_tree(cwd: pathlib.Path | str, rev: str = "HEAD", *, git: GitRunner = run_git) -> tuple[str, str]:
    """Return `(commit_sha, tree_sha)` for `rev` (default HEAD)."""
    return rev_parse(cwd, f"{rev}^{{commit}}", git=git), rev_parse(cwd, f"{rev}^{{tree}}", git=git)


def git_common_dir(cwd: pathlib.Path | str, *, git: GitRunner = run_git) -> pathlib.Path:
    out = _git_ok(git, cwd, "rev-parse", "--git-common-dir").strip()
    p = pathlib.Path(out)
    if not p.is_absolute():
        p = pathlib.Path(cwd) / p
    return p.resolve()


def _unquote_git_path(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        body = raw[1:-1]
        try:
            return body.encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return body
    return raw


def parse_porcelain_z(stdout: str) -> list[str]:
    """Parse `git status --porcelain -z` output; renames/copies yield BOTH paths."""
    paths: list[str] = []
    entries = stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        paths.append(normalize_pattern(path))
        if "R" in status or "C" in status:
            if i < len(entries) and entries[i]:
                paths.append(normalize_pattern(entries[i]))
            i += 1
    return paths


def uncommitted_changes(worktree: pathlib.Path | str, *, git: GitRunner = run_git) -> list[str]:
    """All staged, unstaged and untracked paths in the working tree."""
    out = _git_ok(git, worktree, "status", "--porcelain", "-z", "-uall")
    return sorted(set(parse_porcelain_z(out)))


def merge_base(cwd: pathlib.Path | str, base_ref: str, head: str = "HEAD", *, git: GitRunner = run_git) -> str:
    return _git_ok(git, cwd, "merge-base", base_ref, head).strip()


def committed_changes(
    cwd: pathlib.Path | str,
    base_ref: str,
    head: str = "HEAD",
    *,
    git: GitRunner = run_git,
) -> list[str]:
    """Paths changed by commits in `<merge-base(base_ref, head)>..head` (renames split into delete+add)."""
    mb = merge_base(cwd, base_ref, head, git=git)
    out = _git_ok(git, cwd, "diff", "--name-only", "--no-renames", "-z", f"{mb}..{head}")
    return sorted({normalize_pattern(p) for p in out.split("\0") if p})


# ---------------------------------------------------------------------------
# Boundary verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BoundaryReport:
    committed: tuple[str, ...] = ()
    uncommitted: tuple[str, ...] = ()
    committed_violations: tuple[str, ...] = ()
    uncommitted_violations: tuple[str, ...] = ()

    @property
    def violations(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.committed_violations) | set(self.uncommitted_violations)))

    @property
    def clean_worktree(self) -> bool:
        return not self.uncommitted

    @property
    def ok(self) -> bool:
        return not self.violations


def out_of_bounds(paths: Iterable[str], owned_paths: Sequence[str], ignored: Sequence[str] = DEFAULT_IGNORED_PATTERNS) -> list[str]:
    bad: list[str] = []
    for p in paths:
        norm = normalize_pattern(p)
        if not norm or path_matches_any(norm, ignored):
            continue
        if not path_matches_any(norm, owned_paths):
            bad.append(norm)
    return sorted(set(bad))


def check_owned_boundaries(
    worktree: pathlib.Path | str,
    owned_paths: Sequence[str],
    base_ref: str = "main",
    *,
    head: str = "HEAD",
    include_uncommitted: bool = True,
    ignored: Sequence[str] = DEFAULT_IGNORED_PATTERNS,
    git: GitRunner = run_git,
) -> BoundaryReport:
    committed = committed_changes(worktree, base_ref, head, git=git)
    uncommitted = uncommitted_changes(worktree, git=git) if include_uncommitted else []
    uncommitted = [p for p in uncommitted if not path_matches_any(p, ignored)]
    return BoundaryReport(
        committed=tuple(committed),
        uncommitted=tuple(uncommitted),
        committed_violations=tuple(out_of_bounds(committed, owned_paths, ignored)),
        uncommitted_violations=tuple(out_of_bounds(uncommitted, owned_paths, ignored)),
    )


def assert_boundaries(report: BoundaryReport, *, require_clean: bool) -> None:
    if report.violations:
        raise SecurityViolation("OUT_OF_BOUNDS", "changes outside owned_paths", report.violations)
    if require_clean and not report.clean_worktree:
        raise SecurityViolation("DIRTY_WORKTREE", "uncommitted changes must be committed before verify", report.uncommitted)


def lock_verify_cwd(
    assigned_worktree: pathlib.Path | str,
    requested_cwd: pathlib.Path | str | None = None,
    *,
    expected_branch: str | None = None,
    git: GitRunner = run_git,
) -> pathlib.Path:
    """Return the canonical verify CWD; reject any `--cwd` override pointing elsewhere."""
    assigned = pathlib.Path(assigned_worktree).resolve()
    if not assigned.is_dir():
        raise SecurityViolation("CWD_LOCKED", f"assigned worktree does not exist: {assigned}")
    if requested_cwd is not None and pathlib.Path(requested_cwd).resolve() != assigned:
        raise SecurityViolation("CWD_LOCKED", f"verify must run in assigned worktree {assigned}, not {requested_cwd}")
    top = pathlib.Path(_git_ok(git, assigned, "rev-parse", "--show-toplevel").strip()).resolve()
    if top != assigned:
        raise SecurityViolation("CWD_LOCKED", f"assigned worktree {assigned} is not a git worktree root ({top})")
    if expected_branch:
        branch = _git_ok(git, assigned, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if branch != expected_branch:
            raise SecurityViolation("CWD_LOCKED", f"worktree is on '{branch}', expected '{expected_branch}'")
    return assigned


# ---------------------------------------------------------------------------
# HMAC secret & signing
# ---------------------------------------------------------------------------


def secret_path(repo: pathlib.Path | str, *, git: GitRunner = run_git) -> pathlib.Path:
    return git_common_dir(repo, git=git) / SECRET_DIR_NAME / SECRET_FILE_NAME


def load_or_create_secret(repo: pathlib.Path | str, *, git: GitRunner = run_git) -> bytes:
    """Load (or atomically create with mode 0600) the HMAC secret in `<git-common-dir>/harness/secret`."""
    path = secret_path(repo, git=git)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as fh:
            fh.write(secrets.token_hex(SECRET_BYTES).encode("ascii"))
            fh.flush()
            os.fsync(fh.fileno())
    st = path.stat()
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise SecurityViolation("INSECURE_SECRET", f"{path} must be mode 0600 (found {oct(stat.S_IMODE(st.st_mode))})")
    key = path.read_bytes().strip()
    if len(key) < 32:
        raise SecurityViolation("INSECURE_SECRET", f"{path} is too short")
    return key


def canonical_json(data: Mapping[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def hmac_hex(key: bytes, payload: bytes) -> str:
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _receipt_payload(receipt: VerificationReceipt) -> bytes:
    body = receipt.to_dict()
    body.pop("hmac_sha256", None)
    return canonical_json(body)


def sign_receipt(receipt: VerificationReceipt, key: bytes) -> VerificationReceipt:
    return replace(receipt, hmac_sha256=hmac_hex(key, _receipt_payload(receipt)))


def receipt_signature_valid(receipt: VerificationReceipt, key: bytes) -> bool:
    if not receipt.hmac_sha256:
        return False
    return hmac.compare_digest(receipt.hmac_sha256, hmac_hex(key, _receipt_payload(receipt)))


def build_receipt(
    *,
    task_id: str,
    agent_id: str,
    attempt: int,
    worktree: pathlib.Path | str,
    commands: Sequence[str],
    exit_codes: Sequence[int],
    key: bytes,
    verified_at: str | None = None,
    summary: str = "",
    ci_evidence: Mapping[str, Any] | None = None,
    git: GitRunner = run_git,
) -> VerificationReceipt:
    head_sha, tree_sha = head_and_tree(worktree, git=git)
    local_ok = bool(commands) and len(exit_codes) == len(commands) and all(c == 0 for c in exit_codes)
    if ci_evidence:
        ci_ok = (
            ci_evidence.get("passed") is True
            and str(ci_evidence.get("head_sha") or "").strip() == head_sha
            and (
                "sha_verified" not in ci_evidence
                or ci_evidence.get("sha_verified") is True
            )
        )
        passed = (local_ok if commands else True) and ci_ok
    else:
        passed = local_ok
    receipt = VerificationReceipt(
        task_id=task_id,
        agent_id=agent_id,
        attempt=attempt,
        verified_at=verified_at or _utcnow_iso(),
        head_sha=head_sha,
        tree_sha=tree_sha,
        commands=tuple(commands),
        passed=passed,
        exit_codes=tuple(exit_codes),
        worktree_path=str(pathlib.Path(worktree).resolve()),
        summary=summary,
        ci_evidence=ci_evidence or {},
    )
    return sign_receipt(receipt, key)


def _utcnow_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_receipt_ci_evidence(
    ci_evidence: Mapping[str, Any] | None,
    *,
    current_head: str,
    require_ci: bool = False,
) -> list[str]:
    problems: list[str] = []
    if not ci_evidence:
        if require_ci:
            problems.append("CI_EVIDENCE_MISSING: receipt is missing required ci_evidence")
        return problems
    if not isinstance(ci_evidence, Mapping):
        return ["CI_EVIDENCE_MALFORMED: ci_evidence must be a mapping"]

    ev_head = str(ci_evidence.get("head_sha") or "").strip()
    if ev_head != current_head:
        problems.append(
            f"CI_HEAD_SHA_MISMATCH: ci_evidence bound to {ev_head[:12] or '<empty>'}, expected {current_head[:12]}"
        )
    if ci_evidence.get("passed") is not True:
        problems.append("CI_NOT_PASSED: ci_evidence reports CI verification did not pass")
    if "sha_verified" in ci_evidence and ci_evidence.get("sha_verified") is not True:
        problems.append("CI_SHA_UNVERIFIED: ci_evidence did not verify head_sha across CI runs")

    runs = ci_evidence.get("runs")
    if isinstance(runs, (list, tuple)):
        for run in runs:
            if not isinstance(run, Mapping):
                problems.append("CI_RUN_MALFORMED: ci_evidence run entry is not a mapping")
                continue
            if "head_sha" in run:
                run_sha = str(run.get("head_sha") or "").strip()
                if run_sha != current_head:
                    problems.append(
                        f"CI_RUN_HEAD_SHA_MISMATCH: run '{run.get('workflow_name') or run.get('run_id')}' "
                        f"has head_sha {run_sha[:12] or '<empty>'}, expected {current_head[:12]}"
                    )
            if "passed" in run and run.get("passed") is not True:
                problems.append(
                    f"CI_RUN_FAILED: run '{run.get('workflow_name') or run.get('run_id')}' "
                    f"conclusion={run.get('conclusion')!r}"
                )
    return problems


def validate_receipt(
    receipt: VerificationReceipt | Mapping[str, Any],
    *,
    key: bytes,
    task_id: str,
    current_head: str,
    current_tree: str,
    expected_commands: Sequence[str] | None = None,
    agent_id: str | None = None,
    attempt: int | None = None,
    require_ci: bool = False,
) -> list[str]:
    """Return a list of rejection reasons (empty == valid)."""
    if not isinstance(receipt, VerificationReceipt):
        try:
            receipt = VerificationReceipt.from_dict(receipt)
        except (KeyError, TypeError, ValueError) as exc:
            return [f"MALFORMED_RECEIPT: {exc}"]
    problems: list[str] = []
    if not receipt_signature_valid(receipt, key):
        problems.append("HMAC_INVALID: receipt signature does not verify with the harness secret")
        return problems
    if receipt.task_id != task_id:
        problems.append(f"TASK_MISMATCH: receipt for {receipt.task_id}, expected {task_id}")
    if agent_id is not None and receipt.agent_id != agent_id:
        problems.append(f"AGENT_MISMATCH: receipt agent {receipt.agent_id} != {agent_id}")
    if attempt is not None and receipt.attempt != attempt:
        problems.append(f"ATTEMPT_MISMATCH: receipt attempt {receipt.attempt} != {attempt}")
    if not receipt.passed or any(c != 0 for c in receipt.exit_codes):
        problems.append("NOT_PASSED: verification did not pass")
    if expected_commands is not None and tuple(expected_commands) != receipt.commands:
        problems.append("COMMANDS_MISMATCH: receipt commands differ from task verify_commands")
    if receipt.head_sha != current_head:
        problems.append(f"HEAD_MOVED: verified {receipt.head_sha[:12]} but HEAD is {current_head[:12]}")
    if receipt.tree_sha != current_tree:
        problems.append(f"TREE_MOVED: verified tree {receipt.tree_sha[:12]} but current tree is {current_tree[:12]}")
    problems.extend(
        _validate_receipt_ci_evidence(
            receipt.ci_evidence,
            current_head=current_head,
            require_ci=require_ci,
        )
    )
    return problems


# ---------------------------------------------------------------------------
# Orchestrator privilege tokens
# ---------------------------------------------------------------------------


def sign_privilege_token(
    action: str,
    task_id: str,
    key: bytes,
    *,
    issued_at: int | None = None,
    ttl_seconds: int = 300,
    nonce: str | None = None,
) -> str:
    if action not in PRIVILEGED_ACTIONS:
        raise SecurityViolation("UNKNOWN_ACTION", f"{action} is not a privileged action")
    iat = int(issued_at if issued_at is not None else _dt.datetime.now(_dt.timezone.utc).timestamp())
    payload = {"act": action, "task": task_id, "iat": iat, "exp": iat + int(ttl_seconds), "nonce": nonce or secrets.token_hex(8)}
    raw = canonical_json(payload)
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{body}.{hmac_hex(key, raw)}"


def verify_privilege_token(token: str, action: str, task_id: str, key: bytes, *, now: int | None = None) -> dict[str, Any]:
    try:
        body, sig = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        payload = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise SecurityViolation("TOKEN_MALFORMED", str(exc)) from exc
    if not hmac.compare_digest(sig, hmac_hex(key, raw)):
        raise SecurityViolation("TOKEN_FORGED", "privilege token signature invalid")
    if payload.get("act") != action or payload.get("task") != task_id:
        raise SecurityViolation("TOKEN_SCOPE", f"token scoped to {payload.get('act')}/{payload.get('task')}")
    ts = int(now if now is not None else _dt.datetime.now(_dt.timezone.utc).timestamp())
    if ts > int(payload.get("exp", 0)):
        raise SecurityViolation("TOKEN_EXPIRED", "privilege token expired")
    return payload


# ---------------------------------------------------------------------------
# Lifecycle gates (verify / complete / merge)
# ---------------------------------------------------------------------------


def gate_verify(
    worktree: pathlib.Path | str,
    owned_paths: Sequence[str],
    *,
    base_ref: str = "main",
    requested_cwd: pathlib.Path | str | None = None,
    expected_branch: str | None = None,
    git: GitRunner = run_git,
) -> pathlib.Path:
    """Pre-verify gate: locked CWD, no out-of-bounds commits/edits, clean committed worktree."""
    cwd = lock_verify_cwd(worktree, requested_cwd, expected_branch=expected_branch, git=git)
    assert_boundaries(check_owned_boundaries(cwd, owned_paths, base_ref, git=git), require_clean=True)
    return cwd


def gate_complete(
    worktree: pathlib.Path | str,
    owned_paths: Sequence[str],
    receipt: VerificationReceipt | Mapping[str, Any],
    *,
    key: bytes,
    task_id: str,
    base_ref: str = "main",
    expected_commands: Sequence[str] | None = None,
    agent_id: str | None = None,
    attempt: int | None = None,
    require_ci: bool = False,
    git: GitRunner = run_git,
) -> None:
    assert_boundaries(check_owned_boundaries(worktree, owned_paths, base_ref, git=git), require_clean=True)
    head, tree = head_and_tree(worktree, git=git)
    problems = validate_receipt(
        receipt, key=key, task_id=task_id, current_head=head, current_tree=tree,
        expected_commands=expected_commands, agent_id=agent_id, attempt=attempt,
        require_ci=require_ci,
    )
    if problems:
        raise SecurityViolation("RECEIPT_REJECTED", "; ".join(problems))


def gate_merge(
    repo: pathlib.Path | str,
    task_branch: str,
    owned_paths: Sequence[str],
    receipt: VerificationReceipt | Mapping[str, Any],
    *,
    key: bytes,
    task_id: str,
    base_ref: str = "main",
    token: str | None = None,
    require_token: bool = False,
    require_ci: bool = False,
    git: GitRunner = run_git,
) -> tuple[str, str]:
    """Merge gate on the branch ref itself (worktree may be gone). Returns `(head_sha, tree_sha)`."""
    if require_token or token is not None:
        verify_privilege_token(token or "", "merge", task_id, key)
    report = check_owned_boundaries(repo, owned_paths, base_ref, head=task_branch, include_uncommitted=False, git=git)
    assert_boundaries(report, require_clean=False)
    head, tree = head_and_tree(repo, task_branch, git=git)
    problems = validate_receipt(
        receipt, key=key, task_id=task_id, current_head=head, current_tree=tree,
        require_ci=require_ci,
    )
    if problems:
        raise SecurityViolation("RECEIPT_REJECTED", "; ".join(problems))
    return head, tree


# ---------------------------------------------------------------------------
# Governance helpers & direct-commit guard
# ---------------------------------------------------------------------------


def is_guarded_path(rel_path: str, gov: Mapping[str, Any]) -> bool:
    rel = normalize_pattern(rel_path)
    if not rel or rel.startswith(".worktrees/"):
        return False
    if path_matches_any(rel, gov.get("orchestrator_paths", [])):
        return False
    return path_matches_any(rel, gov.get("guarded_paths", []))


def validate_exemptions(exemptions: Iterable[Mapping[str, Any]]) -> tuple[list[str], list[AuditFinding]]:
    """Return `(valid_prefixes, findings)`; prefixes must be >= 7 lowercase hex chars."""
    valid: list[str] = []
    findings: list[AuditFinding] = []
    for ex in exemptions:
        prefix = str(ex.get("commit", "")).strip().lower()
        if len(prefix) < MIN_EXEMPTION_PREFIX or len(prefix) > 40 or not _HEX_RE.match(prefix):
            findings.append(AuditFinding(
                code="invalid_exemption", severity="error",
                message=f"exemption commit '{prefix}' must be a 7-40 char hex SHA prefix",
                task_id=ex.get("task"),
            ))
            continue
        valid.append(prefix)
    return valid, findings


def append_event(events_path: pathlib.Path | str, event: Mapping[str, Any]) -> None:
    path = pathlib.Path(events_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(event), sort_keys=True, ensure_ascii=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(line)


# ---------------------------------------------------------------------------
# External Ledger & Git Notes (Stealth / Untracked Audit Proofs)
# ---------------------------------------------------------------------------


def record_external_ledger(
    ledger_path: pathlib.Path | str,
    *,
    commit_sha: str,
    task_id: str,
    tree_sha: str = "",
    receipt_hmac: str = "",
    capability: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a commit -> task verification record to an external JSONL ledger."""
    entry: dict[str, Any] = {
        "at": _utcnow_iso(),
        "commit_sha": str(commit_sha).strip(),
        "task_id": str(task_id).strip(),
        "tree_sha": str(tree_sha).strip(),
        "receipt_hmac": str(receipt_hmac).strip(),
        "capability": str(capability).strip(),
    }
    if extra:
        entry["extra"] = dict(extra)
    append_event(ledger_path, entry)
    return entry


def load_external_ledger(ledger_path: pathlib.Path | str) -> list[dict[str, Any]]:
    """Load all JSONL entries from an external ledger (empty list if missing)."""
    path = pathlib.Path(ledger_path)
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def ledger_by_commit(ledger_path: pathlib.Path | str) -> dict[str, dict[str, Any]]:
    """Index external ledger records by lowercase commit SHA (latest entry wins)."""
    mapping: dict[str, dict[str, Any]] = {}
    for entry in load_external_ledger(ledger_path):
        sha = str(entry.get("commit_sha", "")).strip().lower()
        if sha:
            mapping[sha] = entry
    return mapping


def write_git_note(
    repo: pathlib.Path | str,
    commit_sha: str,
    trailers: Mapping[str, str],
    *,
    ref: str = DEFAULT_NOTES_REF,
    git: GitRunner = run_git,
) -> None:
    """Attach trailer key-value lines as a Git note under `ref` (default `refs/notes/agent-harness`)."""
    lines = [f"{k}: {v}" for k, v in trailers.items() if k and v is not None and str(v) != ""]
    body = "\n".join(lines) + ("\n" if lines else "")
    _git_ok(git, repo, "notes", f"--ref={ref}", "add", "-f", "-m", body, commit_sha)


def read_git_note(
    repo: pathlib.Path | str,
    commit_sha: str,
    *,
    ref: str = DEFAULT_NOTES_REF,
    git: GitRunner = run_git,
) -> dict[str, str]:
    """Read and parse `Key: value` lines from a Git note on `commit_sha` (empty dict if absent)."""
    res = git(repo, "notes", f"--ref={ref}", "show", commit_sha)
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        if key and " " not in key:
            out[key] = val.strip()
    return out


def guard_direct_commit(
    staged: Sequence[str],
    gov: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    events_path: pathlib.Path | str | None = None,
    branch: str = "",
    actor: str = "",
    enforcement: str = "strict",
) -> tuple[bool, list[str]]:
    """Return `(allowed, offending)`. Bypass via HARNESS_ALLOW_DIRECT_COMMIT=1 is always recorded."""
    if enforcement not in ENFORCEMENT_MODES:
        raise ValueError(f"Unsupported enforcement mode: {enforcement!r}")
    env = os.environ if env is None else env
    offending = sorted({normalize_pattern(f) for f in staged if is_guarded_path(f, gov)})
    if not offending:
        return True, []
    if enforcement == "advisory":
        if events_path is not None:
            append_event(events_path, {
                "event": "direct_commit_advisory", "at": _utcnow_iso(), "branch": branch,
                "actor": actor or env.get("USER", ""), "files": offending,
            })
        return True, offending
    if env.get("HARNESS_ALLOW_DIRECT_COMMIT") == "1":
        if events_path is None:
            raise SecurityViolation("BYPASS_UNAUDITED", "direct-commit bypass requires an events sink")
        append_event(events_path, {
            "event": "direct_commit_bypass", "at": _utcnow_iso(), "branch": branch,
            "actor": actor or env.get("USER", ""), "files": offending,
        })
        return True, offending
    return False, offending


# ---------------------------------------------------------------------------
# Single-pass Git history audit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogEntry:
    sha: str
    parents: tuple[str, ...]
    subject: str
    task_trailers: tuple[str, ...]
    files: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1


def parse_audit_log(stdout: str) -> list[LogEntry]:
    entries: list[LogEntry] = []
    for chunk in stdout.split(_REC_SEP):
        if not chunk.strip():
            continue
        header, _, rest = chunk.partition("\n")
        parts = header.split(_FIELD_SEP)
        if len(parts) < 4:
            continue
        sha, parents, subject, trailers = parts[0], parts[1].split(), parts[2], parts[3]
        tasks = tuple(t.strip() for t in trailers.split(",") if t.strip())
        files = tuple(normalize_pattern(_unquote_git_path(f)) for f in rest.splitlines() if f.strip())
        entries.append(LogEntry(sha.strip(), tuple(parents), subject, tasks, files))
    return entries


AUDIT_LOG_FORMAT = _REC_SEP + _FIELD_SEP.join(["%H", "%P", "%s", "%(trailers:key=Harness-Task,valueonly,separator=%x2C)"])


def audit_history(
    repo: pathlib.Path | str,
    gov: Mapping[str, Any],
    tasks: Mapping[str, Mapping[str, Any]],
    *,
    since: str | None = None,
    require_trailers: bool = True,
    trailer_mode: str = "commit",
    ledger_path: pathlib.Path | str | None = None,
    notes_ref: str = DEFAULT_NOTES_REF,
    enforcement: str = "strict",
    git: GitRunner = run_git,
) -> list[AuditFinding]:
    """
    Audit the protected branch with a single `git log` pass (in `commit` and
    `external-ledger` modes) or `git notes` resolution (`git-notes` mode).

    `tasks` maps task id (e.g. `T46`) -> `{status, merge_commit, owned_paths}`.
    """
    if trailer_mode not in TRAILER_MODES:
        raise ValueError(f"Unsupported trailer_mode: {trailer_mode!r}")
    if enforcement not in ENFORCEMENT_MODES:
        raise ValueError(f"Unsupported enforcement mode: {enforcement!r}")

    protected = gov.get("protected_branch", "main")
    since = since if since is not None else gov.get("audit_since")
    prefixes, findings = validate_exemptions(gov.get("exemptions", []))
    rev_range = f"{since}..refs/heads/{protected}" if since else f"refs/heads/{protected}"
    res = git(
        repo, "log", "--first-parent", "--diff-merges=first-parent", "--name-only",
        f"--format={AUDIT_LOG_FORMAT}", rev_range,
    )
    if res.returncode != 0:
        findings.append(AuditFinding(code="git_log_failed", severity="error", message=res.stderr.strip()))
        return [replace(f, severity="warning") for f in findings] if enforcement == "advisory" else findings

    by_lower = {tid.lower(): tid for tid in tasks}
    orchestrator = list(gov.get("orchestrator_paths", []))
    seen_task_merges: dict[str, str] = {}
    ledger_map = ledger_by_commit(ledger_path) if (trailer_mode == "external-ledger" and ledger_path is not None) else {}

    def exempted(sha: str) -> bool:
        return any(sha.startswith(p) for p in prefixes)

    def _validate_task_landing(e: LogEntry, tid: str) -> None:
        task = tasks[tid]
        recorded = str(task.get("merge_commit") or "")
        if not recorded or not e.sha.startswith(recorded.lower()) or len(recorded) < MIN_EXEMPTION_PREFIX:
            findings.append(AuditFinding(code="merge_commit_mismatch", severity="error", commit_sha=e.sha, task_id=tid,
                                         message=f"{tid}.merge_commit={recorded or '<unset>'} does not match this merge"))
        if tid in seen_task_merges:
            findings.append(AuditFinding(code="duplicate_task_merge", severity="error", commit_sha=e.sha, task_id=tid,
                                         message=f"{tid} already merged by {seen_task_merges[tid][:10]}"))
        else:
            seen_task_merges[tid] = e.sha
        if str(task.get("status", "")) not in {"done", "verified", "merged"}:
            findings.append(AuditFinding(code="merge_of_unfinished_task", severity="error", commit_sha=e.sha, task_id=tid,
                                         message=f"{tid} status is {task.get('status')!r}"))
        owned = list(task.get("owned_paths", [])) + orchestrator
        bad = out_of_bounds(e.files, owned)
        if bad:
            findings.append(AuditFinding(code="merge_out_of_bounds", severity="error", commit_sha=e.sha, task_id=tid,
                                         message=f"merge of {tid} changes files outside owned_paths", paths=bad))

    for e in parse_audit_log(res.stdout):
        if exempted(e.sha):
            continue
        if not e.is_merge:
            # In stealth/notes modes, a linear/squashed task landing commit may carry proof in ledger or git notes.
            linear_tid: str | None = None
            if trailer_mode == "external-ledger":
                entry = ledger_map.get(e.sha.lower())
                if entry and str(entry.get("task_id", "")).strip():
                    raw_tid = str(entry["task_id"]).strip()
                    linear_tid = by_lower.get(raw_tid.lower(), raw_tid)
            elif trailer_mode == "git-notes":
                guarded_probe = [f for f in e.files if is_guarded_path(f, gov)]
                if guarded_probe:
                    note = read_git_note(repo, e.sha, ref=notes_ref, git=git)
                    raw_tid = note.get("Harness-Task", "").strip()
                    if raw_tid:
                        linear_tid = by_lower.get(raw_tid.lower(), raw_tid)

            if linear_tid is not None:
                if linear_tid not in tasks:
                    findings.append(AuditFinding(
                        code="spoofed_merge", severity="error", commit_sha=e.sha,
                        task_id=linear_tid, message=f"{trailer_mode} proof names unknown task {linear_tid}",
                    ))
                else:
                    _validate_task_landing(e, linear_tid)
                continue

            guarded = [f for f in e.files if is_guarded_path(f, gov)]
            if guarded:
                findings.append(AuditFinding(
                    code="direct_commit", severity="error", commit_sha=e.sha,
                    message=f"non-merge commit on {protected} touches guarded paths: {e.subject}", paths=guarded,
                ))
            continue

        m = _MERGE_SUBJECT_RE.match(e.subject)
        subject_tid = by_lower.get(m.group(1).lower()) if m else None

        if trailer_mode == "external-ledger":
            entry = ledger_map.get(e.sha.lower())
            raw_tid = str(entry.get("task_id", "")).strip() if entry else ""
            trailer_tids = {by_lower.get(raw_tid.lower(), raw_tid)} if raw_tid else set()
        elif trailer_mode == "git-notes":
            note = read_git_note(repo, e.sha, ref=notes_ref, git=git)
            raw_tid = note.get("Harness-Task", "").strip()
            trailer_tids = {by_lower.get(raw_tid.lower(), raw_tid)} if raw_tid else set()
        else:
            trailer_tids = {by_lower.get(t.lower(), t) for t in e.task_trailers}

        if len(trailer_tids) > 1:
            findings.append(AuditFinding(code="spoofed_merge", severity="error", commit_sha=e.sha,
                                         message=f"multiple Harness-Task trailers {sorted(trailer_tids)}"))
            continue
        trailer_tid = next(iter(trailer_tids), None)
        if m and subject_tid is None:
            findings.append(AuditFinding(code="untracked_merge", severity="error", commit_sha=e.sha,
                                         message=f"merge of unregistered branch: {e.subject}"))
            continue
        if trailer_tid is not None and trailer_tid not in tasks:
            findings.append(AuditFinding(code="spoofed_merge", severity="error", commit_sha=e.sha,
                                         task_id=trailer_tid, message=f"Harness-Task trailer names unknown task {trailer_tid}"))
            continue
        if subject_tid and trailer_tid and subject_tid != trailer_tid:
            findings.append(AuditFinding(code="spoofed_merge", severity="error", commit_sha=e.sha, task_id=subject_tid,
                                         message=f"subject claims {subject_tid} but Harness-Task trailer is {trailer_tid}"))
            continue
        tid = trailer_tid or subject_tid
        if tid is None:
            guarded = [f for f in e.files if is_guarded_path(f, gov)]
            if guarded:
                findings.append(AuditFinding(code="untracked_merge", severity="error", commit_sha=e.sha,
                                             message=f"merge of non-task branch touches guarded paths: {e.subject}", paths=guarded))
            continue
        if trailer_tid is None and require_trailers:
            proof_label = {
                "commit": "a Harness-Task trailer",
                "git-notes": f"a git note in {notes_ref}",
                "external-ledger": "an external-ledger entry",
            }[trailer_mode]
            findings.append(AuditFinding(code="spoofed_merge", severity="error", commit_sha=e.sha, task_id=tid,
                                         message=f"merge subject names a task but lacks {proof_label}"))
            continue
        _validate_task_landing(e, tid)

    if enforcement == "advisory":
        return [replace(f, severity="warning") for f in findings]
    return findings


def audit_task_branch(
    repo: pathlib.Path | str,
    task_id: str,
    owned_paths: Sequence[str],
    *,
    base_ref: str = "main",
    git: GitRunner = run_git,
) -> list[AuditFinding]:
    """Audit an unmerged `task/<id>` branch for committed out-of-bounds files."""
    branch = f"task/{task_id.lower()}"
    report = check_owned_boundaries(repo, owned_paths, base_ref, head=branch, include_uncommitted=False, git=git)
    if report.violations:
        return [AuditFinding(code="branch_out_of_bounds", severity="error", task_id=task_id,
                             message=f"{branch} commits files outside owned_paths", paths=report.violations)]
    return []
