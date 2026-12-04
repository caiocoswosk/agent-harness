#!/usr/bin/env python3
"""
Unit tests for Harness v2 foundation (T43):
  1. Immutable domain models and Protocol ports (.harness/core/ports.py)
  2. URI-based PluginRegistry for built-in and dynamic plugin:// adapters (.harness/providers/registry.py)
  3. Segment-accurate glob matching and exact wildcard overlap detection (.harness/core/glob_match.py)
  4. POSIX umask-respecting atomic file I/O (.harness/core/glob_match.py)
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core.glob_match import (  # noqa: E402
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    glob_base_prefix,
    is_glob,
    normalize_pattern,
    owned_sets_overlap,
    path_matches_any,
    path_matches_pattern,
    paths_overlap,
    segment_matches,
    segments_overlap,
)
from agent_harness.core.ports import (  # noqa: E402
    AuditFinding,
    DispatchGrant,
    LeaseCoordinator,
    LeaseRecord,
    ProviderConfigError,
    TaskBoardProvider,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.providers.registry import (  # noqa: E402
    DEFAULT_BOARD_URI,
    DEFAULT_COORDINATOR_URI,
    PluginRegistry,
    ProviderURI,
    parse_provider_uri,
    resolve_provider_uris,
)


# ---------------------------------------------------------------------------
# In-memory reference adapters used for protocol & registry tests
# ---------------------------------------------------------------------------


class _FakeBoard:
    def __init__(self, root: pathlib.Path | None = None, target: str = "", params: dict | None = None):
        self.root = root
        self.target = target
        self.params = params or {}
        self._tasks: dict[str, TaskSpec] = {}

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
        existing = self._tasks[task_id]
        updated = dataclasses.replace(existing, status=status, merge_commit=merge_commit)
        self._tasks[task_id] = updated
        return updated


class _FakeCoordinator:
    def __init__(self, target: str = "origin", **kwargs):
        self.target = target
        self.extra = kwargs
        self._leases: dict[str, LeaseRecord] = {}
        self._merged: set[str] = set()

    @classmethod
    def from_uri(cls, uri: ProviderURI, *, root: pathlib.Path | None = None) -> _FakeCoordinator:
        return cls(target=uri.target or "origin", root=root, params=dict(uri.params))

    def list_leases(self) -> list[LeaseRecord]:
        return list(self._leases.values())

    def get_lease(self, task_id: str) -> LeaseRecord | None:
        return self._leases.get(task_id)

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
        rec = LeaseRecord(
            task_id=task_id,
            agent_id=agent_id,
            status=TaskStatus.RESERVED,
            owned_paths=owned_paths,
            exclusive_resources=exclusive_resources,
            runtime=runtime,
        )
        self._leases[task_id] = rec
        return rec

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
        rec = LeaseRecord(
            task_id=task_id,
            agent_id=agent_id,
            status=TaskStatus.IN_PROGRESS,
            attempt=attempt,
            owned_paths=owned_paths,
            exclusive_resources=exclusive_resources,
            runtime=runtime,
        )
        self._leases[task_id] = rec
        return rec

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
        cur = self._leases[task_id]
        iters = cur.iterations + (1 if increment_iteration else 0)
        sigs = cur.error_sigs + ((error_sig,) if error_sig else ())
        updated = dataclasses.replace(cur, iterations=iters, error_sigs=sigs, note=note)
        self._leases[task_id] = updated
        return updated

    def mark_verified(
        self,
        task_id: str,
        agent_id: str,
        receipt: VerificationReceipt,
    ) -> LeaseRecord:
        cur = self._leases[task_id]
        updated = dataclasses.replace(cur, status=TaskStatus.VERIFIED, head_sha=receipt.head_sha)
        self._leases[task_id] = updated
        return updated

    def mark_merged(
        self,
        task_id: str,
        merge_commit: str,
        *,
        receipt: VerificationReceipt | None = None,
    ) -> LeaseRecord:
        self._merged.add(task_id)
        cur = self._leases.get(task_id) or LeaseRecord(task_id=task_id, agent_id="orchestrator")
        updated = dataclasses.replace(cur, status=TaskStatus.MERGED, head_sha=merge_commit)
        self._leases[task_id] = updated
        return updated

    def release(
        self,
        task_id: str,
        agent_id: str,
        *,
        status: TaskStatus = TaskStatus.FAILED,
        reason: str = "",
        preserve_work: bool = True,
    ) -> None:
        self._leases.pop(task_id, None)

    def reap_stale(self, now_iso: str | None = None) -> list[LeaseRecord]:
        return []

    def is_merged(self, task_id: str) -> bool:
        return task_id in self._merged


class _BrokenProvider:
    def list_tasks(self) -> list[TaskSpec]:
        return []


# ---------------------------------------------------------------------------
# 1. Domain Models & Protocols
# ---------------------------------------------------------------------------


class TestPortsAndModels(unittest.TestCase):
    def test_domain_models_are_immutable_and_round_trip(self) -> None:
        spec = TaskSpec.from_dict(
            {
                "id": "T43",
                "title": "Ports & Glob",
                "phase": "phase-9",
                "kind": "chore",
                "capability": "L3",
                "depends_on": ["T42"],
                "owned_paths": [".harness/core/ports.py"],
                "readonly_paths": ["docs/plans/phase-9-universal-harness.md"],
                "exclusive_resources": ["e2e-port"],
                "verify_commands": ["python3 -m unittest"],
                "dod": ["passes"],
                "status": "pending",
                "metadata": {"priority": "high"},
            }
        )
        self.assertEqual(spec.status, TaskStatus.PENDING)
        self.assertFalse(spec.status.is_terminal)
        self.assertFalse(spec.status.unlocks_dependents)
        self.assertTrue(TaskStatus.MERGED.unlocks_dependents)
        self.assertFalse(TaskStatus.VERIFIED.unlocks_dependents)

        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.title = "mutated"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            spec.metadata["priority"] = "low"  # type: ignore[index]

        self.assertEqual(TaskSpec.from_dict(spec.to_dict()), spec)

        lease = LeaseRecord.from_dict(
            {
                "task_id": "T43",
                "agent_id": "worker-1",
                "status": "in_progress",
                "owned_paths": ["src/*.ts"],
                "error_sigs": ["ERR_1"],
            }
        )
        self.assertEqual(LeaseRecord.from_dict(lease.to_dict()), lease)

        grant = DispatchGrant(
            grant_id="g-1",
            task_id="T43",
            required_level="L3",
            resolved_class="standard",
            resolved_effort="medium",
            selector="default",
            session_fingerprint="fp-123",
            issued_at="2026-12-02T19:00:00Z",
            expires_at="2026-12-02T19:05:00Z",
            signature="deadbeef",
        )
        self.assertEqual(DispatchGrant.from_dict(grant.to_dict()), grant)

        receipt = VerificationReceipt(
            task_id="T43",
            agent_id="worker-1",
            attempt=1,
            verified_at="2026-12-02T19:02:00Z",
            head_sha="a" * 40,
            tree_sha="b" * 40,
            commands=("python3 -m unittest",),
            passed=True,
            exit_codes=(0,),
            hmac_sha256="c" * 64,
        )
        self.assertEqual(VerificationReceipt.from_dict(receipt.to_dict()), receipt)

        finding = AuditFinding(
            code="OUT_OF_BOUNDS_COMMIT",
            severity="error",
            message="Unowned file modified",
            commit_sha="1" * 40,
            task_id="T43",
            paths=("src/unowned.ts",),
        )
        self.assertEqual(AuditFinding.from_dict(finding.to_dict()), finding)

    def test_runtime_checkable_protocols(self) -> None:
        self.assertIsInstance(_FakeBoard(), TaskBoardProvider)
        self.assertIsInstance(_FakeCoordinator(), LeaseCoordinator)
        self.assertNotIsInstance(_BrokenProvider(), TaskBoardProvider)
        self.assertNotIsInstance(_BrokenProvider(), LeaseCoordinator)


# ---------------------------------------------------------------------------
# 2. PluginRegistry & URI Discovery
# ---------------------------------------------------------------------------


class TestPluginRegistry(unittest.TestCase):
    def test_parse_provider_uris(self) -> None:
        md = parse_provider_uri("markdown://docs/tasks?strict=true")
        self.assertEqual(md.scheme, "markdown")
        self.assertEqual(md.target, "docs/tasks")
        self.assertIsNone(md.plugin_spec)
        self.assertEqual(md.params["strict"], "true")

        abs_md = parse_provider_uri("markdown:///var/tmp/tasks")
        self.assertEqual(abs_md.target, "/var/tmp/tasks")

        git = parse_provider_uri("git://origin?offline=1")
        self.assertEqual(git.scheme, "git")
        self.assertEqual(git.target, "origin")
        self.assertEqual(git.params["offline"], "1")

        plug = parse_provider_uri("plugin://my_pkg.adapters:GitHubBoard/acme/repo?project=7")
        self.assertEqual(plug.scheme, "plugin")
        self.assertEqual(plug.plugin_spec, "my_pkg.adapters:GitHubBoard")
        self.assertEqual(plug.target, "acme/repo")
        self.assertEqual(plug.params["project"], "7")

        for bad in ("", "no-scheme", "://missing", "plugin://missing_colon", "plugin://bad mod:Cls"):
            with self.assertRaises(ProviderConfigError):
                parse_provider_uri(bad)

    def test_builtin_schemes_and_lazy_registration(self) -> None:
        reg = PluginRegistry()
        self.assertIn("markdown", reg.board_schemes)
        self.assertIn("git", reg.coordinator_schemes)

        # Registering callable or lazy string spec overrides cleanly
        reg.register_board("markdown", _FakeBoard)
        reg.register_coordinator("git", f"{__name__}:_FakeCoordinator")

        board = reg.create_board("markdown://docs/tasks?readonly=0", root="/tmp/repo")
        self.assertIsInstance(board, _FakeBoard)
        self.assertEqual(board.target, "docs/tasks")
        self.assertEqual(board.root, pathlib.Path("/tmp/repo"))
        self.assertEqual(board.params["readonly"], "0")

        coord = reg.create_coordinator("git://upstream?offline=true", root="/tmp/repo")
        self.assertIsInstance(coord, _FakeCoordinator)
        self.assertEqual(coord.target, "upstream")
        self.assertEqual(coord.extra["params"]["offline"], "true")

    def test_external_plugin_uri_dynamic_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_file = pathlib.Path(tmpdir) / "ext_github_plugin.py"
            plugin_file.write_text(
                "\n".join(
                    [
                        "from agent_harness.core.ports import TaskSpec, TaskStatus",
                        "class GitHubIssuesBoard:",
                        "    def __init__(self, target='', params=None, root=None):",
                        "        self.target = target",
                        "        self.params = params or {}",
                        "        self.root = root",
                        "    def list_tasks(self): return []",
                        "    def get_task(self, task_id): return None",
                        "    def save_task(self, task): return task",
                        "    def delete_task(self, task_id): return False",
                        "    def update_status(self, task_id, status, *, merge_commit=None):",
                        "        return TaskSpec(id=task_id, title='x', status=status)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            sys.path.insert(0, tmpdir)
            try:
                reg = PluginRegistry()
                board = reg.create_board(
                    "plugin://ext_github_plugin:GitHubIssuesBoard/org/repo?token_env=GH_TOKEN",
                    root=tmpdir,
                )
                self.assertIsInstance(board, TaskBoardProvider)
                self.assertEqual(board.target, "org/repo")
                self.assertEqual(board.params["token_env"], "GH_TOKEN")
            finally:
                sys.path.remove(tmpdir)
                sys.modules.pop("ext_github_plugin", None)

    def test_registry_rejects_unknown_scheme_and_broken_protocol(self) -> None:
        reg = PluginRegistry()
        with self.assertRaises(ProviderConfigError):
            reg.create_board("linear://team-eng")

        with self.assertRaises(ProviderConfigError) as ctx:
            reg.create_board(f"plugin://{__name__}:_BrokenProvider")
        self.assertIn("TaskBoardProvider", str(ctx.exception))
        self.assertIn("save_task", str(ctx.exception))

        with self.assertRaises(ProviderConfigError):
            reg.create_coordinator(f"plugin://{__name__}:_BrokenProvider")

    def test_resolve_provider_uris_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            # 1. Defaults when no local.json and no env
            self.assertEqual(
                resolve_provider_uris(root=root, env={}),
                (DEFAULT_BOARD_URI, DEFAULT_COORDINATOR_URI),
            )

            # 2. .harness/local.json overrides defaults
            local_cfg = root / ".harness" / "local.json"
            atomic_write_json(
                local_cfg,
                {
                    "providers": {
                        "board": "markdown://custom/tasks",
                        "coordinator": "git://local",
                    }
                },
            )
            self.assertEqual(
                resolve_provider_uris(root=root, env={}),
                ("markdown://custom/tasks", "git://local"),
            )

            # 3. Environment variables override local.json
            self.assertEqual(
                resolve_provider_uris(
                    root=root,
                    env={
                        "HARNESS_BOARD": "plugin://acme.board:LinearBoard",
                        "HARNESS_COORDINATOR": "plugin://acme.lease:RestLease",
                    },
                ),
                ("plugin://acme.board:LinearBoard", "plugin://acme.lease:RestLease"),
            )


# ---------------------------------------------------------------------------
# 3. Segment-Accurate Glob Matching & Overlap Detection
# ---------------------------------------------------------------------------


class TestGlobMatchingAndOverlap(unittest.TestCase):
    def test_normalization_and_helpers(self) -> None:
        self.assertEqual(normalize_pattern("./src//components/"), "src/components")
        self.assertEqual(normalize_pattern(r"src\utils\a.ts"), "src/utils/a.ts")
        self.assertTrue(is_glob("src/*.ts"))
        self.assertFalse(is_glob("src/app.ts"))
        self.assertEqual(glob_base_prefix("src/features/**/index.ts"), "src/features")

    def test_single_star_never_crosses_directories(self) -> None:
        # Cross-directory false positive present in Python fnmatch MUST be False
        self.assertTrue(path_matches_pattern("src/app.ts", "src/*.ts"))
        self.assertFalse(path_matches_pattern("src/sub/app.ts", "src/*.ts"))
        self.assertFalse(path_matches_pattern("src/a/b/app.ts", "src/*.ts"))
        self.assertFalse(path_matches_pattern("docs/plans/phase-9.md", "docs/*.md"))
        self.assertTrue(path_matches_pattern("docs/ROADMAP.md", "docs/*.md"))

        # ? and character classes never match /
        self.assertTrue(path_matches_pattern("src/a.ts", "src/?.ts"))
        self.assertFalse(path_matches_pattern("src/a/b.ts", "src/?.ts"))
        self.assertTrue(segment_matches("a1", "a[0-9]"))
        self.assertFalse(segment_matches("ax", "a[0-9]"))
        self.assertTrue(segment_matches("ax", "a[!0-9]"))

    def test_double_star_recursive_matching(self) -> None:
        self.assertTrue(path_matches_pattern("src/app.ts", "src/**/*.ts"))
        self.assertTrue(path_matches_pattern("src/a/app.ts", "src/**/*.ts"))
        self.assertTrue(path_matches_pattern("src/a/b/c/app.ts", "src/**/*.ts"))
        self.assertFalse(path_matches_pattern("src/a/b/app.tsx", "src/**/*.ts"))

        self.assertTrue(path_matches_pattern("src", "src/**"))
        self.assertTrue(path_matches_pattern("src/a.ts", "src/**"))
        self.assertTrue(path_matches_pattern("src/a/b.ts", "src/**"))
        self.assertFalse(path_matches_pattern("src2/a.ts", "src/**"))

        # Non-glob directory prefix containment
        self.assertTrue(path_matches_pattern("src/components/Button.tsx", "src/components"))
        self.assertFalse(path_matches_pattern("src/components2/Button.tsx", "src/components"))
        self.assertTrue(path_matches_any("src/app.ts", ["docs/**", "src/*.ts"]))

    def test_wildcard_vs_wildcard_overlap_fixed(self) -> None:
        # Overlapping single-level and multi-level globs (false negatives in v1)
        self.assertTrue(segments_overlap("*.ts", "app.*"))
        self.assertTrue(paths_overlap("src/*.ts", "src/app.*"))
        self.assertTrue(paths_overlap("src/test_*.py", "src/*_auth.py"))
        self.assertTrue(paths_overlap("a/*/c.ts", "a/b/*.ts"))
        self.assertTrue(paths_overlap("src/a?c.ts", "src/a[x-z]c.ts"))
        self.assertTrue(paths_overlap("src/**/*.ts", "src/**/app.*"))
        self.assertTrue(paths_overlap("a/**/x/**", "a/**/y/**"))
        self.assertTrue(paths_overlap("src/components", "src/components/*.tsx"))

    def test_disjoint_globs_do_not_false_positive(self) -> None:
        self.assertFalse(segments_overlap("*.ts", "*.py"))
        self.assertFalse(segments_overlap("*.ts", "*.tsx"))
        self.assertFalse(segments_overlap("a[0-9]", "a[a-z]"))
        self.assertFalse(paths_overlap("src/*.ts", "src/*.py"))
        self.assertFalse(paths_overlap("src/*.ts", "src/sub/*.ts"))
        self.assertFalse(paths_overlap("docs/*.md", "docs/plans/*.md"))
        self.assertFalse(paths_overlap("src/app.ts", "src/**/*.py"))
        self.assertFalse(paths_overlap("a/**/foo.ts", "a/**/bar.ts"))
        self.assertFalse(paths_overlap("a/*/c.ts", "a/b/*.py"))
        self.assertFalse(paths_overlap("src/a/**", "src/b/**"))

    def test_owned_sets_overlap(self) -> None:
        conflicts = owned_sets_overlap(
            ["src/*.ts", "docs/*.md"],
            ["src/app.*", "docs/plans/*.md"],
        )
        self.assertEqual(conflicts, [("src/*.ts", "src/app.*")])
        self.assertEqual(
            owned_sets_overlap(["src/a/**"], ["src/b/**"]),
            [],
        )


# ---------------------------------------------------------------------------
# 4. POSIX Umask-Respecting Atomic File I/O
# ---------------------------------------------------------------------------


class TestAtomicWrites(unittest.TestCase):
    def test_new_file_respects_umask_and_avoids_0600_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            old_umask = os.umask(0o022)
            try:
                f_default = root / "nested" / "config.txt"
                atomic_write_text(f_default, "hello\n")
                self.assertEqual(f_default.read_text(encoding="utf-8"), "hello\n")
                self.assertEqual(stat.S_IMODE(os.stat(f_default).st_mode), 0o644)

                os.umask(0o027)
                f_restricted = root / "group_read.json"
                atomic_write_json(f_restricted, {"ok": True})
                self.assertEqual(json.loads(f_restricted.read_text(encoding="utf-8")), {"ok": True})
                self.assertEqual(stat.S_IMODE(os.stat(f_restricted).st_mode), 0o640)

                os.umask(0o077)
                f_private = root / "private.bin"
                atomic_write_bytes(f_private, b"\x00\x01")
                self.assertEqual(stat.S_IMODE(os.stat(f_private).st_mode), 0o600)
            finally:
                os.umask(old_umask)

    def test_overwrite_preserves_existing_file_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            script = pathlib.Path(tmpdir) / "hook.sh"
            script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
            os.chmod(script, 0o755)

            atomic_write_text(script, "#!/bin/sh\necho new\n")
            self.assertEqual(script.read_text(encoding="utf-8"), "#!/bin/sh\necho new\n")
            self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o755)

            # Explicit mode override takes precedence (e.g., 0600 secret files)
            atomic_write_text(script, "secret-token", mode=0o600)
            self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o600)

            # Verify no temp files leaked
            leftovers = [p.name for p in pathlib.Path(tmpdir).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
