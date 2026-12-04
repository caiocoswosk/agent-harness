"""Project bootstrapper for `agent-harness bootstrap`.

Scaffolds lightweight project-local configuration (`.harness/governance.json`,
`.githooks/pre-commit`, `AGENTS.md`, optional Claude Code / Antigravity adapters,
GitHub Actions workflow, and `.gitignore` hygiene) into any Git repository.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from typing import Any

from agent_harness.core.glob_match import atomic_write_json, atomic_write_text

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"

BASE_GUARDED_PATHS: list[str] = [
    ".harness/governance.json",
    ".harness/capabilities.json",
    ".githooks/**",
    "AGENTS.md",
    "CLAUDE.md",
    ".agents/**",
    ".claude/**",
    ".github/**",
    ".gitignore",
]

STACK_GUARDED_PRESETS: dict[str, list[str]] = {
    "generic": [
        "src/**",
        "scripts/**",
    ],
    "node": [
        "src/**",
        "scripts/**",
        "public/**",
        "e2e/**",
        "index.html",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "tsconfig*.json",
        "vite.config.*",
        "vitest*.config.*",
        "playwright.config.*",
        "next.config.*",
    ],
    "python": [
        "src/**",
        "tests/**",
        "scripts/**",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "uv.lock",
        "poetry.lock",
        "requirements*.txt",
    ],
    "go": [
        "cmd/**",
        "internal/**",
        "pkg/**",
        "scripts/**",
        "go.mod",
        "go.sum",
    ],
    "rust": [
        "src/**",
        "crates/**",
        "tests/**",
        "scripts/**",
        "Cargo.toml",
        "Cargo.lock",
    ],
}

DEFAULT_ORCHESTRATOR_PATHS: list[str] = [
    "docs/plans/**",
    "docs/tasks/**",
    ".harness/local.json",
]

GITIGNORE_ENTRIES: tuple[str, ...] = (
    ".worktrees/",
    ".harness/local.json",
)


def detect_stack_presets(root: pathlib.Path) -> list[str]:
    """Detect repository technology stacks from common manifest files."""
    detected: list[str] = []
    if (root / "package.json").is_file():
        detected.append("node")
    if (
        (root / "pyproject.toml").is_file()
        or (root / "setup.py").is_file()
        or (root / "requirements.txt").is_file()
    ):
        detected.append("python")
    if (root / "go.mod").is_file():
        detected.append("go")
    if (root / "Cargo.toml").is_file():
        detected.append("rust")
    return detected or ["generic"]


def build_guarded_paths(presets: list[str]) -> list[str]:
    """Combine stack presets and harness infrastructure guarded paths without duplicates."""
    seen: set[str] = set()
    result: list[str] = []
    for preset in presets:
        for pat in STACK_GUARDED_PRESETS.get(preset, STACK_GUARDED_PRESETS["generic"]):
            if pat not in seen:
                seen.add(pat)
                result.append(pat)
    for pat in BASE_GUARDED_PATHS:
        if pat not in seen:
            seen.add(pat)
            result.append(pat)
    return result


def _render_template(rel_path: str, variables: dict[str, str]) -> str:
    raw = (TEMPLATES_DIR / rel_path).read_text(encoding="utf-8")
    for key, value in variables.items():
        raw = raw.replace(f"{{{{{key}}}}}", value)
    return raw


def _git_head_short(root: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return None


def _git_current_branch(root: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            if branch and branch != "HEAD":
                return branch
    except OSError:
        pass
    return None


def _write_if_needed(
    target: pathlib.Path,
    content: str,
    *,
    force: bool,
    executable: bool = False,
    created: list[str],
    skipped: list[str],
    root: pathlib.Path,
) -> None:
    rel = target.relative_to(root).as_posix()
    if target.exists() and not force:
        skipped.append(rel)
        return
    atomic_write_text(target, content)
    if executable:
        target.chmod(target.stat().st_mode | 0o111)
    created.append(rel)


def _ensure_gitignore(root: pathlib.Path) -> list[str]:
    gi = root / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_lines]
    if not missing:
        return []
    parts = [existing.rstrip("\n")] if existing.strip() else []
    parts.append("\n# agent-harness runtime artifacts\n" + "\n".join(missing) + "\n")
    new_text = "\n".join(parts).lstrip("\n")
    atomic_write_text(gi, new_text)
    return missing


def parse_runtimes(raw: str) -> set[str]:
    cleaned = raw.strip().lower()
    if cleaned in ("", "all"):
        return {"claude", "antigravity"}
    if cleaned == "none":
        return set()
    aliases = {
        "claude": "claude",
        "claude_code": "claude",
        "claude-code": "claude",
        "antigravity": "antigravity",
        "agy": "antigravity",
    }
    out: set[str] = set()
    for token in cleaned.split(","):
        tok = token.strip()
        if not tok:
            continue
        if tok not in aliases:
            raise ValueError(f"Unsupported runtime adapter '{tok}'. Expected: all, none, claude, antigravity.")
        out.add(aliases[tok])
    return out


def bootstrap_project(
    root: pathlib.Path,
    *,
    preset: str = "auto",
    runtimes: str = "all",
    protected_branch: str | None = None,
    project_name: str | None = None,
    cli_cmd: str | None = None,
    github_repo: str | None = None,
    harness_ref: str = "v1",
    force: bool = False,
    install_hooks: bool = True,
    with_ci: bool = True,
    commit: bool = False,
    baseline_tag: str = "harness-baseline",
) -> dict[str, Any]:
    """Scaffold agent-harness files into `root` idempotently."""
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)

    resolved_cli = (cli_cmd or os.environ.get("HARNESS_CLI_CMD", "agent-harness")).strip() or "agent-harness"
    resolved_name = (project_name or root.name).strip() or "project"
    resolved_branch = (protected_branch or _git_current_branch(root) or "main").strip()
    runtime_set = parse_runtimes(runtimes)

    if preset == "auto":
        presets = detect_stack_presets(root)
    else:
        presets = [p.strip().lower() for p in preset.split(",") if p.strip()]
        for p in presets:
            if p not in STACK_GUARDED_PRESETS:
                raise ValueError(
                    f"Unknown preset '{p}'. Valid presets: auto, {', '.join(sorted(STACK_GUARDED_PRESETS))}."
                )

    created: list[str] = []
    skipped: list[str] = []

    variables = {
        "PROJECT_NAME": resolved_name,
        "CLI_CMD": resolved_cli,
        "PROTECTED_BRANCH": resolved_branch,
        "HARNESS_REF": harness_ref,
        "GITHUB_REPO": (github_repo or "OWNER/agent-harness").strip(),
    }

    # 1. Governance config
    gov_path = root / ".harness" / "governance.json"
    if gov_path.exists() and not force:
        skipped.append(".harness/governance.json")
    else:
        gov_doc = {
            "protected_branch": resolved_branch,
            "audit_since": baseline_tag if commit else _git_head_short(root),
            "guarded_paths": build_guarded_paths(presets),
            "orchestrator_paths": list(DEFAULT_ORCHESTRATOR_PATHS),
            "exemptions": [],
            "require_trailers": True,
        }
        atomic_write_json(gov_path, gov_doc)
        created.append(".harness/governance.json")

    # 2. Task & plan directories
    for keep_rel in ("docs/tasks/.gitkeep", "docs/plans/.gitkeep"):
        _write_if_needed(root / keep_rel, "", force=force, created=created, skipped=skipped, root=root)

    # 3. Vendor-neutral AGENTS.md
    _write_if_needed(
        root / "AGENTS.md",
        _render_template("AGENTS.md.tmpl", variables),
        force=force,
        created=created,
        skipped=skipped,
        root=root,
    )

    # 4. Pre-commit hook
    _write_if_needed(
        root / ".githooks" / "pre-commit",
        _render_template("githooks/pre-commit.tmpl", variables),
        force=force,
        executable=True,
        created=created,
        skipped=skipped,
        root=root,
    )

    # 5. Claude Code adapters
    if "claude" in runtime_set:
        claude_files = [
            ("CLAUDE.md", "CLAUDE.md.tmpl"),
            (".claude/settings.json", "claude/settings.json.tmpl"),
            (".claude/agents/implementer.md", "claude/agents/implementer.md.tmpl"),
            (".claude/agents/verifier.md", "claude/agents/verifier.md.tmpl"),
            (".claude/commands/intake.md", "claude/commands/intake.md.tmpl"),
            (".claude/commands/orchestrate.md", "claude/commands/orchestrate.md.tmpl"),
            (".claude/commands/status.md", "claude/commands/status.md.tmpl"),
        ]
        for dst_rel, tmpl_rel in claude_files:
            _write_if_needed(
                root / dst_rel,
                _render_template(tmpl_rel, variables),
                force=force,
                created=created,
                skipped=skipped,
                root=root,
            )

    # 6. Antigravity adapters
    if "antigravity" in runtime_set:
        agy_files = [
            (".agents/hooks.json", "antigravity/hooks.json.tmpl"),
            (".agents/skills/harness-orchestrator/SKILL.md", "antigravity/skills/harness-orchestrator/SKILL.md.tmpl"),
            (".agents/skills/harness-worker/SKILL.md", "antigravity/skills/harness-worker/SKILL.md.tmpl"),
        ]
        for dst_rel, tmpl_rel in agy_files:
            _write_if_needed(
                root / dst_rel,
                _render_template(tmpl_rel, variables),
                force=force,
                created=created,
                skipped=skipped,
                root=root,
            )

    # 7. GitHub Actions governance workflow
    if with_ci:
        wf_tmpl = (
            "github/harness-governance-reusable.yml.tmpl"
            if github_repo
            else "github/harness-governance.yml.tmpl"
        )
        _write_if_needed(
            root / ".github" / "workflows" / "harness-governance.yml",
            _render_template(wf_tmpl, variables),
            force=force,
            created=created,
            skipped=skipped,
            root=root,
        )

    # 8. .gitignore hygiene
    added_gitignore = _ensure_gitignore(root)

    # 9. Configure core.hooksPath if inside a git repo
    hooks_configured = False
    baseline_commit: str | None = None
    if install_hooks and (root / ".git").exists():
        res = subprocess.run(
            ["git", "config", "core.hooksPath", ".githooks"],
            cwd=str(root),
            capture_output=True,
            text=True,
        )
        hooks_configured = res.returncode == 0

    # 10. Optional one-shot bootstrap commit + baseline tag (anchors audit_since cleanly)
    if commit and (root / ".git").exists():
        paths_to_stage = list(created)
        if added_gitignore and ".gitignore" not in paths_to_stage:
            paths_to_stage.append(".gitignore")
        if paths_to_stage:
            subprocess.run(["git", "add", "--", *paths_to_stage], cwd=str(root), capture_output=True, text=True, check=True)
            bin_dir = str(pathlib.Path(sys.executable).resolve().parent)
            path_env = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}".rstrip(os.pathsep)
            commit_env = {**os.environ, "PATH": path_env, "HARNESS_ALLOW_DIRECT_COMMIT": "1"}
            res_c = subprocess.run(
                ["git", "commit", "-q", "-m", "chore(harness): bootstrap agent-harness"],
                cwd=str(root),
                capture_output=True,
                text=True,
                env=commit_env,
            )
            if res_c.returncode != 0:
                raise RuntimeError(f"bootstrap commit failed: {res_c.stderr.strip() or res_c.stdout.strip()}")
            res_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=True,
            )
            baseline_commit = res_sha.stdout.strip()
            subprocess.run(
                ["git", "tag", "-f", baseline_tag, baseline_commit],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=True,
            )

    return {
        "bootstrapped": True,
        "root": str(root),
        "project_name": resolved_name,
        "protected_branch": resolved_branch,
        "presets": presets,
        "runtimes": sorted(runtime_set),
        "created": created,
        "skipped": skipped,
        "gitignore_added": added_gitignore,
        "hooks_configured": hooks_configured,
        "baseline_tag": baseline_tag if baseline_commit else None,
        "baseline_commit": baseline_commit,
    }


__all__ = [
    "BASE_GUARDED_PATHS",
    "DEFAULT_ORCHESTRATOR_PATHS",
    "STACK_GUARDED_PRESETS",
    "TEMPLATES_DIR",
    "bootstrap_project",
    "build_guarded_paths",
    "detect_stack_presets",
    "parse_runtimes",
]
