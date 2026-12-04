"""
Zero-DB `LeaseCoordinator` backed purely by Git refs.

State model (no database, no tracked JSON):
  - Every task lease lives on branch `task/<id>` as a chain of metadata-only
    commits (same tree as their parent) whose message carries a single
    `Harness-Lease: <json>` trailer. The newest such commit is the live lease.
  - Distributed claim = non-force `git push <remote> <sha>:refs/heads/task/<id>`.
    Git's server-side ref lock makes the push a compare-and-swap: of N
    concurrent claimers, exactly one fast-forward wins, the rest are rejected.
  - Without a reachable remote, claims fall back to local
    `git update-ref <ref> <new> <old>` CAS (atomic within one repository).
  - Escalation / failure never deletes work: a new lease commit is appended on
    top of the existing `task/<id>` tip, preserving prior attempt commits.
  - Completion is reconstructed statelessly from Git Commit Trailers on the
    first-parent history of `main` / `<remote>/main` (`Harness-Task`,
    `Harness-Capability`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC`).
    `verified` never unlocks dependents; only a merge trailer does.
  - Merges are serialized by `<git-common-dir>/harness/merge.lock`.

Python 3 stdlib only.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as _dt
import json
import os
import pathlib
import subprocess
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping

from agent_harness.core.ports import (
    HarnessError,
    LeaseConflictError,
    LeaseRecord,
    ProviderConfigError,
    TaskStatus,
    VerificationReceipt,
)

if TYPE_CHECKING:
    from agent_harness.providers.registry import ProviderURI


LEASE_TRAILER = "Harness-Lease"
TRAILER_TASK = "Harness-Task"
TRAILER_CAPABILITY = "Harness-Capability"
TRAILER_TREE = "Harness-Verified-Tree"
TRAILER_HMAC = "Harness-Receipt-HMAC"
LEASE_SYNC_MODES: tuple[str, ...] = ("remote", "local-only")
TRAILER_MODES: tuple[str, ...] = ("commit", "git-notes", "external-ledger")

_ZERO_SHA = "0" * 40
_ACTIVE = (TaskStatus.RESERVED, TaskStatus.IN_PROGRESS)
_HARNESS_IDENTITY = {
    "GIT_AUTHOR_NAME": "harness",
    "GIT_AUTHOR_EMAIL": "harness@localhost",
    "GIT_COMMITTER_NAME": "harness",
    "GIT_COMMITTER_EMAIL": "harness@localhost",
}


class GitCommandError(HarnessError):
    """Raised when a git subprocess fails unexpectedly."""

    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()}")
        self.returncode = returncode
        self.stderr = stderr


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(ts: _dt.datetime) -> str:
    return ts.astimezone(_dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> _dt.datetime | None:
    if not value:
        return None
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def task_branch(task_id: str) -> str:
    """Canonical lease branch name for a task (`task/<id-lowercase>`)."""
    return f"task/{str(task_id).strip().lower()}"


def parse_trailers(message: str) -> dict[str, str]:
    """Parse `Key: value` trailer lines from the final paragraph of a commit message."""
    paragraphs = [p for p in message.strip().split("\n\n") if p.strip()]
    if not paragraphs:
        return {}
    out: dict[str, str] = {}
    for line in paragraphs[-1].splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        if key and " " not in key:
            out[key] = val.strip()
    return out


class GitBranchLeaseCoordinator:
    """`LeaseCoordinator` storing leases on `task/<id>` branches (zero database)."""

    def __init__(
        self,
        repo_root: pathlib.Path | str = ".",
        *,
        remote: str = "origin",
        main_branch: str = "main",
        offline: bool = False,
        lease_sync: str = "remote",
        clock: Callable[[], _dt.datetime] | None = None,
        merge_lock_timeout_sec: float = 30.0,
    ) -> None:
        sync_mode = str(lease_sync).strip().lower()
        if sync_mode not in LEASE_SYNC_MODES:
            raise ProviderConfigError(
                f"Unsupported lease_sync mode: {lease_sync!r} (expected one of {LEASE_SYNC_MODES})"
            )
        self.repo_root = pathlib.Path(repo_root).resolve()
        self.remote = remote
        self.main_branch = main_branch
        self.offline = offline
        self.lease_sync = sync_mode
        self._clock = clock or _utcnow
        self.merge_lock_timeout_sec = merge_lock_timeout_sec

    @classmethod
    def from_uri(
        cls, uri: ProviderURI, *, root: pathlib.Path | None = None
    ) -> GitBranchLeaseCoordinator:
        remote = (uri.target or "origin").strip().strip("/") or "origin"
        if "/" in remote:
            raise ProviderConfigError(f"Invalid git remote name in URI: {uri.raw!r}")
        params = dict(uri.params)
        offline = str(params.get("offline", "")).strip().lower() in ("1", "true", "yes")
        local_only = str(params.get("local_only", "")).strip().lower() in ("1", "true", "yes")
        lease_sync = "local-only" if local_only else str(params.get("lease_sync", "remote")).strip().lower()
        return cls(
            root if root is not None else pathlib.Path.cwd(),
            remote=remote,
            main_branch=str(params.get("main", "main")),
            offline=offline,
            lease_sync=lease_sync,
        )

    # ------------------------------------------------------------------ git
    def _git(
        self,
        *args: str,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        full_env = dict(os.environ)
        full_env["GIT_TERMINAL_PROMPT"] = "0"
        if env:
            full_env.update(env)
        proc = subprocess.run(
            ["git", *args],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            env=full_env,
            input=input_text,
        )
        if check and proc.returncode != 0:
            raise GitCommandError(list(args), proc.returncode, proc.stderr)
        return proc

    def _rev(self, ref: str) -> str | None:
        proc = self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and sha else None

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return self._git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    @property
    def git_common_dir(self) -> pathlib.Path:
        raw = self._git("rev-parse", "--git-common-dir").stdout.strip()
        path = pathlib.Path(raw)
        return path if path.is_absolute() else (self.repo_root / path).resolve()

    @property
    def online(self) -> bool:
        if self.offline or self.lease_sync == "local-only":
            return False
        return self._git("remote", "get-url", self.remote, check=False).returncode == 0

    def _fetch(self, *refspecs: str) -> bool:
        """Fetch refspecs from the remote; returns False (offline fallback) on failure."""
        if not self.online:
            return False
        specs = refspecs or (f"+refs/heads/*:refs/remotes/{self.remote}/*",)
        return self._git("fetch", "--quiet", "--prune", self.remote, *specs, check=False).returncode == 0

    def _remote_task_ref(self, task_id: str) -> str:
        return f"refs/remotes/{self.remote}/{task_branch(task_id)}"

    def _fetch_task(self, task_id: str) -> bool:
        if not self.online:
            return False
        branch = task_branch(task_id)
        proc = self._git(
            "fetch", "--quiet", self.remote,
            f"+refs/heads/{branch}:refs/remotes/{self.remote}/{branch}",
            check=False,
        )
        if proc.returncode == 0:
            return True
        # Missing remote branch: drop any stale tracking ref.
        if "couldn't find remote ref" in proc.stderr.lower():
            self._git("update-ref", "-d", self._remote_task_ref(task_id), check=False)
            return True
        return False

    # -------------------------------------------------------------- leases
    def _now(self) -> _dt.datetime:
        return self._clock()

    def _read_lease_at(self, tip: str | None) -> LeaseRecord | None:
        if not tip:
            return None
        proc = self._git("log", "--format=%B%x1e", "-n", "200", tip, check=False)
        for message in proc.stdout.split("\x1e"):
            raw = parse_trailers(message).get(LEASE_TRAILER)
            if raw:
                try:
                    return LeaseRecord.from_dict(json.loads(raw))
                except (ValueError, KeyError):
                    continue
        return None

    def _tips(self, task_id: str) -> tuple[str | None, str | None]:
        local = self._rev(f"refs/heads/{task_branch(task_id)}")
        remote = self._rev(self._remote_task_ref(task_id)) if self.online else None
        return local, remote

    def _authoritative_tip(self, task_id: str) -> str | None:
        local, remote = self._tips(task_id)
        if local and remote:
            if self._is_ancestor(remote, local):
                return local
            return remote
        return local or remote

    def get_lease(self, task_id: str) -> LeaseRecord | None:
        self._fetch_task(task_id)
        return self._read_lease_at(self._authoritative_tip(task_id))

    def list_leases(self) -> list[LeaseRecord]:
        self._fetch()
        prefixes = ["refs/heads/task/"]
        if self.online:
            prefixes.append(f"refs/remotes/{self.remote}/task/")
        ids: set[str] = set()
        for prefix in prefixes:
            out = self._git("for-each-ref", "--format=%(refname)", prefix, check=False).stdout
            for ref in out.split():
                ids.add(ref[len(prefix):])
        records: list[LeaseRecord] = []
        for tid in sorted(ids):
            rec = self._read_lease_at(self._authoritative_tip(tid))
            if rec is not None:
                records.append(rec)
        return records

    def _write_lease(self, task_id: str, record: LeaseRecord, *, subject: str) -> LeaseRecord:
        """Append a metadata-only lease commit on `task/<id>` and publish it via CAS."""
        branch = task_branch(task_id)
        local_ref = f"refs/heads/{branch}"
        online = self.online and self._fetch_task(task_id)
        local, remote = self._tips(task_id)
        if not online:
            remote = None

        if local and remote:
            if self._is_ancestor(remote, local):
                base = local
            elif self._is_ancestor(local, remote):
                base = remote
            else:
                raise LeaseConflictError(f"{branch} diverged between local and {self.remote}")
        else:
            base = local or remote
        if base is None:
            base = self._rev(f"refs/remotes/{self.remote}/{self.main_branch}") if online else None
            base = base or self._rev(f"refs/heads/{self.main_branch}") or self._rev("HEAD")
        if base is None:
            raise HarnessError("Repository has no commits to anchor task branches on")

        record = dataclasses.replace(record, branch=branch)
        payload = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"))
        message = f"{subject}\n\n{LEASE_TRAILER}: {payload}\n"
        tree = self._git("rev-parse", f"{base}^{{tree}}").stdout.strip()
        new_sha = self._git(
            "commit-tree", tree, "-p", base, "-F", "-",
            env=_HARNESS_IDENTITY, input_text=message,
        ).stdout.strip()

        if online:
            push = self._git(
                "push", "--porcelain", self.remote, f"{new_sha}:{local_ref}", check=False
            )
            if push.returncode != 0:
                text = (push.stdout + push.stderr).lower()
                if "rejected" in text or "failed to lock" in text or "!" in push.stdout:
                    raise LeaseConflictError(
                        f"Lost race for {branch}: remote ref moved (non-fast-forward)"
                    )
                raise GitCommandError(["push", self.remote], push.returncode, push.stderr)
            self._git("update-ref", self._remote_task_ref(task_id), new_sha, check=False)
        cas = self._git("update-ref", local_ref, new_sha, local or _ZERO_SHA, check=False)
        if cas.returncode != 0 and not online:
            raise LeaseConflictError(f"Lost local CAS race for {branch}")
        return dataclasses.replace(record, head_sha=new_sha)

    def _acquire(
        self,
        task_id: str,
        agent_id: str,
        *,
        status: TaskStatus,
        ttl_sec: int,
        timeout_sec: int | None,
        owned_paths: tuple[str, ...],
        exclusive_resources: tuple[str, ...],
        runtime: str,
        attempt: int,
    ) -> LeaseRecord:
        now = self._now()
        current = self.get_lease(task_id)
        if self.is_merged(task_id):
            raise LeaseConflictError(f"Task {task_id} is already merged")
        if current is not None:
            expires = _parse_iso(current.expires_at)
            live = current.status in _ACTIVE and expires is not None and expires > now
            if current.status in (TaskStatus.VERIFIED, TaskStatus.MERGED, TaskStatus.DONE):
                raise LeaseConflictError(f"Task {task_id} is already {current.status.value}")
            if live and current.agent_id != agent_id:
                raise LeaseConflictError(
                    f"Task {task_id} is {current.status.value} by {current.agent_id} until {current.expires_at}"
                )
            if current.status == TaskStatus.IN_PROGRESS and live and status == TaskStatus.RESERVED:
                raise LeaseConflictError(f"Task {task_id} is already in progress")
            if current.status in (TaskStatus.FAILED, TaskStatus.BLOCKED) or (
                current.status in _ACTIVE and not live
            ):
                attempt = max(attempt, current.attempt + 1) if current.status != TaskStatus.RESERVED else max(attempt, current.attempt)
            else:
                attempt = max(attempt, current.attempt)
        deadline = ""
        if timeout_sec is not None:
            deadline = _iso(now + _dt.timedelta(seconds=timeout_sec))
        record = LeaseRecord(
            task_id=task_id,
            agent_id=agent_id,
            status=status,
            attempt=attempt,
            runtime=runtime,
            claimed_at=_iso(now),
            last_heartbeat=_iso(now),
            expires_at=_iso(now + _dt.timedelta(seconds=ttl_sec)),
            hard_deadline=deadline,
            owned_paths=owned_paths,
            exclusive_resources=exclusive_resources,
        )
        return self._write_lease(
            task_id, record, subject=f"harness: {status.value} {task_id} by {agent_id} (attempt {attempt})"
        )

    def reserve(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 120,
        owned_paths: tuple[str, ...] = (),
        exclusive_resources: tuple[str, ...] = (),
        runtime: str = "generic",
    ) -> LeaseRecord:
        return self._acquire(
            task_id, agent_id, status=TaskStatus.RESERVED, ttl_sec=ttl_sec, timeout_sec=None,
            owned_paths=owned_paths, exclusive_resources=exclusive_resources,
            runtime=runtime, attempt=1,
        )

    def claim(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 240,
        timeout_sec: int = 900,
        owned_paths: tuple[str, ...] = (),
        exclusive_resources: tuple[str, ...] = (),
        runtime: str = "generic",
        attempt: int = 1,
    ) -> LeaseRecord:
        return self._acquire(
            task_id, agent_id, status=TaskStatus.IN_PROGRESS, ttl_sec=ttl_sec,
            timeout_sec=timeout_sec, owned_paths=owned_paths,
            exclusive_resources=exclusive_resources, runtime=runtime, attempt=attempt,
        )

    def _require_owner(self, task_id: str, agent_id: str) -> LeaseRecord:
        current = self.get_lease(task_id)
        if current is None or current.agent_id != agent_id:
            raise LeaseConflictError(f"Agent {agent_id} does not hold the lease for {task_id}")
        return current

    def heartbeat(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 240,
        increment_iteration: bool = False,
        error_sig: str | None = None,
        note: str = "",
    ) -> LeaseRecord:
        current = self._require_owner(task_id, agent_id)
        if current.status != TaskStatus.IN_PROGRESS:
            raise LeaseConflictError(f"Cannot heartbeat {task_id} in status {current.status.value}")
        now = self._now()
        expires = _parse_iso(current.expires_at)
        if expires is not None and expires <= now:
            raise LeaseConflictError(f"Lease for {task_id} expired at {current.expires_at}")
        updated = dataclasses.replace(
            current,
            last_heartbeat=_iso(now),
            expires_at=_iso(now + _dt.timedelta(seconds=ttl_sec)),
            iterations=current.iterations + (1 if increment_iteration else 0),
            error_sigs=current.error_sigs + ((error_sig,) if error_sig else ()),
            note=note or current.note,
        )
        return self._write_lease(task_id, updated, subject=f"harness: heartbeat {task_id}")

    def mark_verified(
        self, task_id: str, agent_id: str, receipt: VerificationReceipt
    ) -> LeaseRecord:
        current = self._require_owner(task_id, agent_id)
        if current.status != TaskStatus.IN_PROGRESS:
            raise LeaseConflictError(f"Cannot verify {task_id} in status {current.status.value}")
        if not receipt.passed:
            raise HarnessError(f"Receipt for {task_id} did not pass verification")
        updated = dataclasses.replace(
            current, status=TaskStatus.VERIFIED, last_heartbeat=_iso(self._now()),
            note=f"verified tree {receipt.tree_sha}",
        )
        return self._write_lease(task_id, updated, subject=f"harness: verified {task_id}")

    def release(
        self,
        task_id: str,
        agent_id: str,
        *,
        status: TaskStatus = TaskStatus.FAILED,
        reason: str = "",
        preserve_work: bool = True,
    ) -> None:
        current = self.get_lease(task_id)
        if current is None:
            return
        if current.agent_id != agent_id and agent_id != "*":
            raise LeaseConflictError(f"Agent {agent_id} does not hold the lease for {task_id}")
        if not preserve_work:
            branch = task_branch(task_id)
            if self.online:
                self._git("push", self.remote, f":refs/heads/{branch}", check=False)
                self._git("update-ref", "-d", self._remote_task_ref(task_id), check=False)
            self._git("update-ref", "-d", f"refs/heads/{branch}", check=False)
            return
        updated = dataclasses.replace(
            current, status=TaskStatus.coerce(status), last_heartbeat=_iso(self._now()),
            expires_at=_iso(self._now()), note=reason or current.note,
        )
        self._write_lease(task_id, updated, subject=f"harness: release {task_id} ({updated.status.value})")

    def reap_stale(self, now_iso: str | None = None) -> list[LeaseRecord]:
        now = _parse_iso(now_iso) if now_iso else self._now()
        now = now or self._now()
        reaped: list[LeaseRecord] = []
        for rec in self.list_leases():
            expires = _parse_iso(rec.expires_at)
            deadline = _parse_iso(rec.hard_deadline)
            stale = expires is not None and expires <= now
            timed_out = deadline is not None and deadline <= now
            if rec.status in _ACTIVE and (stale or timed_out):
                try:
                    self.release(rec.task_id, rec.agent_id, status=TaskStatus.FAILED,
                                 reason="stale lease reaped", preserve_work=True)
                except LeaseConflictError:
                    continue
                reaped.append(rec)
        return reaped

    # --------------------------------------------------------------- merge
    @contextlib.contextmanager
    def merge_lock(self) -> Iterator[pathlib.Path]:
        """Serialize merges via an O_EXCL lock file in `<git-common-dir>/harness/`."""
        lock_dir = self.git_common_dir / "harness"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / "merge.lock"
        start = time.monotonic()
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                break
            except FileExistsError:
                if time.monotonic() - start > self.merge_lock_timeout_sec:
                    raise LeaseConflictError(f"Merge lock busy: {lock_path}")
                time.sleep(0.05)
        try:
            os.write(fd, f"{os.getpid()}\n".encode())
            os.close(fd)
            yield lock_path
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(lock_path)

    def merge_task(
        self,
        task_id: str,
        *,
        title: str = "",
        capability: str = "",
        receipt: VerificationReceipt | None = None,
        trailer_mode: str = "commit",
    ) -> str:
        """
        Merge `task/<id>` into main with optional Harness trailers (serialized + CAS).

        Builds the merge commit with `git merge-tree --write-tree` (no worktree
        needed), advances `main` via CAS (and non-force push when online), and
        syncs the checked-out working tree if `main` is the current branch.
        When `trailer_mode != "commit"` (e.g. `"external-ledger"` or `"git-notes"`),
        `Harness-*` trailers are omitted from the commit message.
        """
        if trailer_mode not in TRAILER_MODES:
            raise ProviderConfigError(
                f"Unsupported trailer_mode: {trailer_mode!r} (expected one of {TRAILER_MODES})"
            )
        current = self.get_lease(task_id)
        if current is None or current.status != TaskStatus.VERIFIED:
            raise LeaseConflictError(f"Task {task_id} must be verified before merge")
        with self.merge_lock():
            online = self._fetch()
            tip = self._authoritative_tip(task_id)
            main_ref = f"refs/heads/{self.main_branch}"
            local_main = self._rev(main_ref)
            remote_main = self._rev(f"refs/remotes/{self.remote}/{self.main_branch}") if online else None
            main = local_main
            if remote_main and (not local_main or self._is_ancestor(local_main, remote_main)):
                main = remote_main
            if not main or not tip:
                raise HarnessError(f"Cannot resolve {self.main_branch} or task branch for {task_id}")
            merged = self._git("merge-tree", "--write-tree", main, tip, check=False)
            if merged.returncode != 0:
                raise LeaseConflictError(f"Merge conflict merging {task_branch(task_id)}")
            tree = merged.stdout.split()[0]
            subject = f"Merge {task_branch(task_id)}" + (f": {title}" if title else "")
            if trailer_mode == "commit":
                trailers = [f"{TRAILER_TASK}: {task_id}"]
                if capability:
                    trailers.append(f"{TRAILER_CAPABILITY}: {capability}")
                if receipt is not None:
                    trailers.append(f"{TRAILER_TREE}: {receipt.tree_sha}")
                    if receipt.hmac_sha256:
                        trailers.append(f"{TRAILER_HMAC}: {receipt.hmac_sha256}")
                message = subject + "\n\n" + "\n".join(trailers) + "\n"
            else:
                message = subject + "\n"
            merge_sha = self._git(
                "commit-tree", tree, "-p", main, "-p", tip, "-F", "-",
                env=_HARNESS_IDENTITY, input_text=message,
            ).stdout.strip()
            if online:
                push = self._git("push", "--porcelain", self.remote, f"{merge_sha}:{main_ref}", check=False)
                if push.returncode != 0:
                    raise LeaseConflictError(f"{self.main_branch} moved on {self.remote}; retry merge")
                self._git("update-ref", f"refs/remotes/{self.remote}/{self.main_branch}", merge_sha, check=False)
            head_ref = self._git("symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
            is_bare = self._git("rev-parse", "--is-bare-repository").stdout.strip() == "true"
            if head_ref == main_ref and not is_bare and local_main:
                self._git("read-tree", "-m", "-u", local_main, merge_sha)
            cas = self._git("update-ref", main_ref, merge_sha, local_main or _ZERO_SHA, check=False)
            if cas.returncode != 0 and not online:
                raise LeaseConflictError(f"Local {self.main_branch} moved during merge")
        self.mark_merged(task_id, merge_sha, receipt=receipt)
        return merge_sha

    def mark_merged(
        self,
        task_id: str,
        merge_commit: str,
        *,
        receipt: VerificationReceipt | None = None,
    ) -> LeaseRecord:
        current = self.get_lease(task_id)
        if current is None:
            raise LeaseConflictError(f"No lease recorded for {task_id}")
        updated = dataclasses.replace(
            current, status=TaskStatus.MERGED, last_heartbeat=_iso(self._now()),
            note=f"merged as {merge_commit}",
        )
        return self._write_lease(task_id, updated, subject=f"harness: merged {task_id}")

    # ------------------------------------------------- stateless reconstruction
    def completed_tasks(self) -> dict[str, dict[str, str]]:
        """Reconstruct merged tasks from trailers on first-parent main / remote main."""
        refs = [f"refs/heads/{self.main_branch}"]
        if self.online:
            self._fetch(f"+refs/heads/{self.main_branch}:refs/remotes/{self.remote}/{self.main_branch}")
            refs.append(f"refs/remotes/{self.remote}/{self.main_branch}")
        refs = [r for r in refs if self._rev(r)]
        if not refs:
            return {}
        out = self._git("log", "--first-parent", "--format=%H%x1f%B%x1e", *refs, check=False).stdout
        completed: dict[str, dict[str, str]] = {}
        for chunk in out.split("\x1e"):
            if "\x1f" not in chunk:
                continue
            sha, _, body = chunk.strip().partition("\x1f")
            trailers = parse_trailers(body)
            tid = trailers.get(TRAILER_TASK)
            if tid and tid not in completed:
                completed[tid] = {"merge_commit": sha, **trailers}
        return completed

    def is_merged(self, task_id: str) -> bool:
        return task_id in self.completed_tasks()

    def dependencies_satisfied(self, depends_on: tuple[str, ...] | list[str]) -> bool:
        """Dependents unlock only once every parent is merged (never merely verified)."""
        done = self.completed_tasks()
        return all(dep in done for dep in depends_on)


__all__ = [
    "GitBranchLeaseCoordinator",
    "GitCommandError",
    "LEASE_SYNC_MODES",
    "LEASE_TRAILER",
    "TRAILER_CAPABILITY",
    "TRAILER_HMAC",
    "TRAILER_MODES",
    "TRAILER_TASK",
    "TRAILER_TREE",
    "parse_trailers",
    "task_branch",
]
