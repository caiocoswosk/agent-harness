"""Read-only repository inspection for `agent-harness inspect`.

Scans a repository quickly with zero mutations to detect Git history/age
(greenfield vs brownfield), technology stacks/manifests/lockfiles, CI workflows,
existing Git hooks, agent instruction files (with Git tracked status), docs
directories, repository size/LFS indicators, existing harness files, and
actionable setup recommendations.

Pure Python 3.10+ stdlib + Git only.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from typing import Any, Mapping

BROWNFIELD_COMMIT_THRESHOLD = 10
BROWNFIELD_FILE_THRESHOLD = 50
SPARSE_WORKTREE_FILE_THRESHOLD = 2000

STACK_MANIFESTS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile"),
    "node": ("package.json", "pnpm-workspace.yaml", "tsconfig.json"),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
    "ruby": ("Gemfile",),
    "dotnet": ("Directory.Build.props", "global.json"),
}

DOTNET_GLOB_PATTERNS: tuple[str, ...] = ("*.csproj", "*.fsproj", "*.vbproj", "*.sln")

STACK_LOCKFILES: dict[str, tuple[str, ...]] = {
    "python": ("uv.lock", "poetry.lock", "Pipfile.lock"),
    "node": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"),
    "go": ("go.sum",),
    "rust": ("Cargo.lock",),
    "java": ("gradle.lockfile",),
    "ruby": ("Gemfile.lock",),
    "dotnet": ("packages.lock.json",),
}

AGENT_DOC_CANDIDATES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    ".claude",
    ".agents",
    ".cursorrules",
    ".github/copilot-instructions.md",
)

DOCS_CANDIDATES: tuple[str, ...] = (
    "README.md",
    "docs",
    "adr",
    "docs/adr",
    "wiki",
)

STATIC_CI_FILES: tuple[tuple[str, str], ...] = (
    (".gitlab-ci.yml", "gitlab_ci"),
    ("Jenkinsfile", "jenkins"),
    (".circleci/config.yml", "circleci"),
    ("azure-pipelines.yml", "azure_pipelines"),
)


def _run_git(cwd: pathlib.Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only git command, returning None if git is unavailable or times out."""
    try:
        return subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _resolve_git_context(root: pathlib.Path) -> tuple[bool, pathlib.Path, pathlib.Path | None]:
    """Return `(is_git_repo, effective_root, git_common_dir)` without mutating anything."""
    res = _run_git(root, "rev-parse", "--is-inside-work-tree")
    if res is None or res.returncode != 0 or res.stdout.strip().lower() != "true":
        return False, root, None

    top_res = _run_git(root, "rev-parse", "--show-toplevel")
    effective_root = (
        pathlib.Path(top_res.stdout.strip()).resolve()
        if top_res is not None and top_res.returncode == 0 and top_res.stdout.strip()
        else root
    )

    common_res = _run_git(effective_root, "rev-parse", "--git-common-dir")
    common_dir: pathlib.Path | None = None
    if common_res is not None and common_res.returncode == 0 and common_res.stdout.strip():
        raw_common = pathlib.Path(common_res.stdout.strip())
        if not raw_common.is_absolute():
            raw_common = effective_root / raw_common
        common_dir = raw_common.resolve()
    return True, effective_root, common_dir


def _git_current_branch(root: pathlib.Path) -> str | None:
    res = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if res is not None and res.returncode == 0:
        branch = res.stdout.strip()
        if branch and branch != "HEAD":
            return branch
        if branch == "HEAD":
            return None
    # Handle unborn branch (fresh `git init` with 0 commits)
    sym = _run_git(root, "symbolic-ref", "--short", "HEAD")
    if sym is not None and sym.returncode == 0 and sym.stdout.strip():
        return sym.stdout.strip()
    return None


def _git_default_branch(root: pathlib.Path, current_branch: str | None) -> str | None:
    sym = _run_git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if sym is not None and sym.returncode == 0 and sym.stdout.strip():
        ref = sym.stdout.strip()
        return ref.split("/", 1)[1] if "/" in ref else ref

    for candidate in ("main", "master"):
        chk = _run_git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}")
        if chk is not None and chk.returncode == 0:
            return candidate
    return current_branch


def _git_commit_count(root: pathlib.Path) -> int:
    res = _run_git(root, "rev-list", "--count", "HEAD")
    if res is not None and res.returncode == 0:
        try:
            return int(res.stdout.strip())
        except ValueError:
            return 0
    return 0


def _git_tracked_files(root: pathlib.Path) -> set[str]:
    res = _run_git(root, "ls-files", "-z")
    if res is None or res.returncode != 0:
        return set()
    return {entry.replace("\\", "/") for entry in res.stdout.split("\0") if entry}


def _git_config_get(root: pathlib.Path, key: str) -> str | None:
    res = _run_git(root, "config", "--get", key)
    if res is not None and res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return None


def _detect_stacks(root: pathlib.Path) -> dict[str, list[str]]:
    detected: list[str] = []
    manifests: list[str] = []
    lockfiles: list[str] = []

    for stack, files in STACK_MANIFESTS.items():
        stack_found = False
        for rel in files:
            if (root / rel).is_file():
                manifests.append(rel)
                stack_found = True
        if stack == "dotnet":
            for pattern in DOTNET_GLOB_PATTERNS:
                for match in sorted(root.glob(pattern)):
                    if match.is_file():
                        manifests.append(match.name)
                        stack_found = True
        if stack_found and stack not in detected:
            detected.append(stack)

    for stack, files in STACK_LOCKFILES.items():
        for rel in files:
            if (root / rel).is_file():
                lockfiles.append(rel)
                if stack not in detected:
                    detected.append(stack)

    if not detected:
        detected = ["generic"]

    return {
        "detected": detected,
        "manifests": sorted(set(manifests)),
        "lockfiles": sorted(set(lockfiles)),
    }


def _detect_ci(root: pathlib.Path) -> dict[str, list[str]]:
    providers: list[str] = []
    workflows: list[str] = []

    gh_dir = root / ".github" / "workflows"
    if gh_dir.is_dir():
        gh_files = sorted(
            p.relative_to(root).as_posix()
            for p in gh_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".yml", ".yaml")
        )
        if gh_files:
            providers.append("github_actions")
            workflows.extend(gh_files)

    for rel, provider in STATIC_CI_FILES:
        if (root / rel).is_file():
            if provider not in providers:
                providers.append(provider)
            workflows.append(rel)

    return {
        "providers": sorted(set(providers)),
        "workflows": sorted(set(workflows)),
    }


def _detect_existing_hooks(
    root: pathlib.Path,
    *,
    is_git_repo: bool,
    git_common_dir: pathlib.Path | None,
) -> dict[str, Any]:
    core_hooks_path = _git_config_get(root, "core.hooksPath") if is_git_repo else None
    husky = (root / ".husky").is_dir()
    pre_commit = (root / ".pre-commit-config.yaml").is_file() or (root / ".pre-commit-config.yml").is_file()
    lefthook = any(
        (root / name).is_file()
        for name in ("lefthook.yml", ".lefthook.yml", "lefthook.yaml", ".lefthook.yaml")
    )
    overcommit = (root / ".overcommit.yml").is_file()

    if git_common_dir is not None:
        git_pre_commit = (git_common_dir / "hooks" / "pre-commit").is_file()
    else:
        git_pre_commit = (root / ".git" / "hooks" / "pre-commit").is_file()

    has_external_hooks = bool(
        husky
        or pre_commit
        or lefthook
        or overcommit
        or git_pre_commit
        or (core_hooks_path is not None and core_hooks_path != ".githooks")
    )
    has_any = bool(core_hooks_path or husky or pre_commit or lefthook or overcommit or git_pre_commit)

    return {
        "core_hooks_path": core_hooks_path,
        "husky": husky,
        "pre_commit": pre_commit,
        "lefthook": lefthook,
        "overcommit": overcommit,
        "git_pre_commit_exists": git_pre_commit,
        "has_any": has_any,
        "has_external_hooks": has_external_hooks,
    }


def _detect_agent_docs(root: pathlib.Path, tracked_files: set[str]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for rel in AGENT_DOC_CANDIDATES:
        target = root / rel
        if not target.exists():
            continue
        is_dir = target.is_dir()
        if is_dir:
            prefix = f"{rel}/"
            tracked = any(f.startswith(prefix) for f in tracked_files)
        else:
            tracked = rel in tracked_files
        found.append(
            {
                "path": rel,
                "kind": "dir" if is_dir else "file",
                "tracked": tracked,
            }
        )
    return found


def _detect_docs_dirs(root: pathlib.Path) -> list[str]:
    found: list[str] = []
    for rel in DOCS_CANDIDATES:
        if (root / rel).exists():
            found.append(rel)
    return found


def _detect_git_lfs(root: pathlib.Path, git_common_dir: pathlib.Path | None) -> bool:
    if (root / ".lfsconfig").is_file():
        return True
    attr_candidates: list[pathlib.Path] = [root / ".gitattributes"]
    if git_common_dir is not None:
        attr_candidates.append(git_common_dir / "info" / "attributes")

    for attr_file in attr_candidates:
        if not attr_file.is_file():
            continue
        try:
            text = attr_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "filter=lfs" in line:
                return True
    return False


def _detect_existing_harness(root: pathlib.Path) -> dict[str, Any]:
    config_json = (root / ".harness" / "config.json").is_file()
    governance_json = (root / ".harness" / "governance.json").is_file()
    tasks_json = (root / ".harness" / "tasks.json").is_file()
    docs_tasks = (root / "docs" / "tasks").is_dir()
    return {
        "config_json": config_json,
        "governance_json": governance_json,
        "tasks_json": tasks_json,
        "docs_tasks": docs_tasks,
        "is_initialized": bool(config_json or governance_json or tasks_json or docs_tasks),
    }


def _read_existing_profile(root: pathlib.Path) -> str | None:
    cfg_path = root / ".harness" / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, Mapping):
            storage = data.get("storage")
            if isinstance(storage, Mapping) and isinstance(storage.get("profile"), str):
                return storage["profile"]
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _build_recommendations(
    *,
    root: pathlib.Path,
    is_git_repo: bool,
    repo_age_profile: str,
    ci: Mapping[str, Any],
    existing_hooks: Mapping[str, Any],
    agent_docs: list[dict[str, Any]],
    size: Mapping[str, Any],
    existing_harness: Mapping[str, Any],
) -> dict[str, Any]:
    notes: list[str] = []

    if not is_git_repo:
        notes.append("Directory is not a Git repository; initialize Git ('git init') before bootstrapping.")

    tracked_agent_docs = [
        doc["path"]
        for doc in agent_docs
        if doc.get("tracked") and doc.get("path") in ("AGENTS.md", "CLAUDE.md")
    ]
    existing_profile = _read_existing_profile(root)

    if existing_profile:
        storage_profile = existing_profile
    elif tracked_agent_docs and not existing_harness["is_initialized"]:
        storage_profile = "in-repo-untracked"
        notes.append(
            f"Tracked agent instruction files detected ({', '.join(tracked_agent_docs)}); "
            "use 'in-repo-untracked' or 'external-home' to avoid modifying tracked team files."
        )
    elif repo_age_profile == "brownfield" and (ci["providers"] or existing_hooks["has_external_hooks"]):
        storage_profile = "in-repo-untracked"
        notes.append(
            "Brownfield repository with existing CI/hooks detected; "
            "'in-repo-untracked' enables zero-footprint adoption."
        )
    else:
        storage_profile = "in-repo-tracked"

    if repo_age_profile == "brownfield":
        if ci["providers"] or existing_hooks["has_external_hooks"]:
            enforcement = "advisory"
            notes.append(
                "Start with 'advisory' enforcement so existing team workflows are observed before blocking."
            )
        else:
            enforcement = "scoped"
            notes.append(
                "Use 'scoped' enforcement to govern newly adopted modules incrementally."
            )
    else:
        enforcement = "strict"

    hook_managers: list[str] = []
    if existing_hooks["husky"]:
        hook_managers.append("Husky (.husky/)")
    if existing_hooks["pre_commit"]:
        hook_managers.append("pre-commit (.pre-commit-config.yaml)")
    if existing_hooks["lefthook"]:
        hook_managers.append("Lefthook")
    if existing_hooks["overcommit"]:
        hook_managers.append("Overcommit")
    if existing_hooks["git_pre_commit_exists"]:
        hook_managers.append(".git/hooks/pre-commit")
    if existing_hooks["core_hooks_path"] and existing_hooks["core_hooks_path"] != ".githooks":
        hook_managers.append(f"core.hooksPath={existing_hooks['core_hooks_path']}")

    if hook_managers:
        notes.append(
            f"Existing hook setup detected ({', '.join(hook_managers)}); "
            "keep respect_existing_hooks=True to chain instead of overwriting core.hooksPath."
        )

    if ci["providers"]:
        notes.append(
            f"Existing CI detected ({', '.join(ci['providers'])}); "
            "consider hybrid/CI verification and pull-request delivery."
        )

    if size["recommend_sparse_worktree"]:
        reasons: list[str] = []
        if size["has_lfs"]:
            reasons.append("Git LFS")
        if int(size["tracked_file_count"]) >= SPARSE_WORKTREE_FILE_THRESHOLD:
            reasons.append(f"{size['tracked_file_count']} tracked files")
        notes.append(
            f"Large/LFS repository signal ({', '.join(reasons)}); "
            "sparse-worktree isolation is recommended."
        )

    return {
        "storage_profile": storage_profile,
        "enforcement": enforcement,
        "respect_existing_hooks": True,
        "notes": notes,
    }


def inspect_repository(repo_root: pathlib.Path | str) -> dict[str, Any]:
    """Inspect a repository read-only and return structured environment diagnostics."""
    requested_root = pathlib.Path(repo_root).resolve()
    is_git_repo, effective_root, git_common_dir = _resolve_git_context(requested_root)

    current_branch = _git_current_branch(effective_root) if is_git_repo else None
    default_branch = _git_default_branch(effective_root, current_branch) if is_git_repo else None
    commit_count = _git_commit_count(effective_root) if is_git_repo else 0
    tracked_files = _git_tracked_files(effective_root) if is_git_repo else set()
    tracked_file_count = len(tracked_files)

    is_brownfield = is_git_repo and (
        commit_count >= BROWNFIELD_COMMIT_THRESHOLD
        or (commit_count > 0 and tracked_file_count >= BROWNFIELD_FILE_THRESHOLD)
    )
    repo_age_profile = "brownfield" if is_brownfield else "greenfield"

    stacks = _detect_stacks(effective_root)
    ci = _detect_ci(effective_root)
    existing_hooks = _detect_existing_hooks(
        effective_root,
        is_git_repo=is_git_repo,
        git_common_dir=git_common_dir,
    )
    agent_docs = _detect_agent_docs(effective_root, tracked_files)
    docs_dirs = _detect_docs_dirs(effective_root)
    has_lfs = _detect_git_lfs(effective_root, git_common_dir)
    size = {
        "tracked_file_count": tracked_file_count,
        "has_lfs": has_lfs,
        "recommend_sparse_worktree": bool(has_lfs or tracked_file_count >= SPARSE_WORKTREE_FILE_THRESHOLD),
    }
    existing_harness = _detect_existing_harness(effective_root)
    recommendations = _build_recommendations(
        root=effective_root,
        is_git_repo=is_git_repo,
        repo_age_profile=repo_age_profile,
        ci=ci,
        existing_hooks=existing_hooks,
        agent_docs=agent_docs,
        size=size,
        existing_harness=existing_harness,
    )

    return {
        "repo_root": str(effective_root),
        "is_git_repo": is_git_repo,
        "current_branch": current_branch,
        "default_branch": default_branch,
        "commit_count": commit_count,
        "repo_age_profile": repo_age_profile,
        "stacks": stacks,
        "ci": ci,
        "existing_hooks": existing_hooks,
        "agent_docs": agent_docs,
        "docs_dirs": docs_dirs,
        "size": size,
        "existing_harness": existing_harness,
        "recommendations": recommendations,
    }


def render_inspection_text(report: Mapping[str, Any]) -> str:
    """Render a human-readable summary of an `inspect_repository()` report."""
    lines: list[str] = []
    lines.append("Agent Harness Repository Inspection")
    lines.append(f"  Root:           {report.get('repo_root', '')}")
    lines.append(f"  Git repo:       {'yes' if report.get('is_git_repo') else 'no'}")
    if report.get("is_git_repo"):
        lines.append(
            f"  Branches:       current={report.get('current_branch') or '<detached>'}, "
            f"default={report.get('default_branch') or '<unknown>'}"
        )
        lines.append(
            f"  History:        {report.get('commit_count', 0)} commit(s) "
            f"[{report.get('repo_age_profile', 'greenfield')}]"
        )

    stacks = report.get("stacks") or {}
    lines.append(f"  Stacks:         {', '.join(stacks.get('detected') or ['generic'])}")
    if stacks.get("manifests"):
        lines.append(f"  Manifests:      {', '.join(stacks['manifests'])}")
    if stacks.get("lockfiles"):
        lines.append(f"  Lockfiles:      {', '.join(stacks['lockfiles'])}")

    ci = report.get("ci") or {}
    if ci.get("providers"):
        lines.append(
            f"  CI:             {', '.join(ci['providers'])} "
            f"({', '.join(ci.get('workflows') or [])})"
        )
    else:
        lines.append("  CI:             none detected")

    hooks = report.get("existing_hooks") or {}
    hook_flags: list[str] = []
    if hooks.get("core_hooks_path"):
        hook_flags.append(f"core.hooksPath={hooks['core_hooks_path']}")
    if hooks.get("husky"):
        hook_flags.append("husky")
    if hooks.get("pre_commit"):
        hook_flags.append("pre-commit")
    if hooks.get("lefthook"):
        hook_flags.append("lefthook")
    if hooks.get("overcommit"):
        hook_flags.append("overcommit")
    if hooks.get("git_pre_commit_exists"):
        hook_flags.append(".git/hooks/pre-commit")
    lines.append(f"  Existing hooks: {', '.join(hook_flags) if hook_flags else 'none'}")

    agent_docs = report.get("agent_docs") or []
    if agent_docs:
        formatted_docs = [
            f"{d['path']} ({'tracked' if d.get('tracked') else 'untracked'})"
            for d in agent_docs
        ]
        lines.append(f"  Agent docs:     {', '.join(formatted_docs)}")
    else:
        lines.append("  Agent docs:     none")

    docs_dirs = report.get("docs_dirs") or []
    lines.append(f"  Docs paths:     {', '.join(docs_dirs) if docs_dirs else 'none'}")

    size = report.get("size") or {}
    lines.append(
        f"  Size:           {size.get('tracked_file_count', 0)} tracked file(s), "
        f"LFS={'yes' if size.get('has_lfs') else 'no'}, "
        f"sparse_worktree={'recommended' if size.get('recommend_sparse_worktree') else 'standard'}"
    )

    harness = report.get("existing_harness") or {}
    harness_present = [
        k for k in ("config_json", "governance_json", "tasks_json", "docs_tasks") if harness.get(k)
    ]
    lines.append(
        f"  Harness files:  {', '.join(harness_present) if harness_present else 'not initialized'}"
    )

    rec = report.get("recommendations") or {}
    lines.append("Recommendations:")
    lines.append(f"  Storage profile:        {rec.get('storage_profile', 'in-repo-tracked')}")
    lines.append(f"  Governance enforcement: {rec.get('enforcement', 'strict')}")
    lines.append(f"  Respect existing hooks: {'yes' if rec.get('respect_existing_hooks', True) else 'no'}")
    for note in rec.get("notes") or []:
        lines.append(f"  - {note}")

    return "\n".join(lines)


__all__ = [
    "AGENT_DOC_CANDIDATES",
    "BROWNFIELD_COMMIT_THRESHOLD",
    "BROWNFIELD_FILE_THRESHOLD",
    "DOCS_CANDIDATES",
    "SPARSE_WORKTREE_FILE_THRESHOLD",
    "STACK_LOCKFILES",
    "STACK_MANIFESTS",
    "inspect_repository",
    "render_inspection_text",
]
