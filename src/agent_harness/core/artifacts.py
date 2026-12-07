"""
Location-Agnostic Artifact Resolution & Gate Evaluation (`file://`, `mcp://`, `url://`).

Supports:
  - URI parsing and validation for `file://`, `mcp://`, and `url://` references.
  - Logical layout & work-item template interpolation (`{{repo_root}}`, `{{harness_home}}`,
    `{{docs_dir}}`, `{{tasks_dir}}`, `{{id}}`, `{{item_id}}`).
  - Objective gate evaluation with zero external dependencies:
      * `file://`: segment-accurate glob matching, `artifact_exists`, and `artifact_modified`
        (via SHA-256 baseline snapshots, explicit modified path lists, or Git diff/status).
      * `mcp://`: structured `ArtifactAttestation` verification (`uri`, `attested_at`, `actor`,
        `summary`/`version`) with optional human approval.
      * `url://`: recorded confirmation/attestation or human approval carrying the clickable URL.

Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import pathlib
import subprocess
import urllib.parse
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from .glob_match import is_glob, normalize_pattern, path_matches_pattern
from .ports import ArtifactAttestation, ArtifactRef, HarnessError

SUPPORTED_SCHEMES: tuple[str, ...] = ("file", "mcp", "url")
STANDARD_TEMPLATE_VARS: tuple[str, ...] = (
    "{{repo_root}}",
    "{{harness_home}}",
    "{{docs_dir}}",
    "{{tasks_dir}}",
    "{{id}}",
    "{{item_id}}",
)


class ArtifactError(HarnessError, ValueError):
    """Raised when an artifact URI, template, or attestation is invalid."""


def _utcnow_iso() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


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


# ---------------------------------------------------------------------------
# Template Interpolation
# ---------------------------------------------------------------------------


def _normalize_var_key(key: str) -> str:
    cleaned = key.strip()
    if cleaned.startswith("{{") and cleaned.endswith("}}"):
        return cleaned
    return f"{{{{{cleaned}}}}}"


def build_template_vars(
    *,
    layout: Any | None = None,
    repo_root: pathlib.Path | str | None = None,
    harness_home: pathlib.Path | str | None = None,
    docs_dir: pathlib.Path | str | None = None,
    tasks_dir: pathlib.Path | str | None = None,
    item_id: str | None = None,
    id: str | None = None,  # noqa: A002
    extra: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Build normalized `{{var}}` substitution mapping for artifact and workflow templates."""
    result: dict[str, str] = {}
    if layout is not None and hasattr(layout, "template_vars"):
        for k, v in layout.template_vars().items():
            result[_normalize_var_key(str(k))] = str(v)

    if repo_root is not None:
        result["{{repo_root}}"] = str(pathlib.Path(repo_root).expanduser().resolve())
    if harness_home is not None:
        result["{{harness_home}}"] = str(pathlib.Path(harness_home).expanduser().resolve())
    if docs_dir is not None:
        result["{{docs_dir}}"] = str(pathlib.Path(docs_dir).expanduser().resolve())
    if tasks_dir is not None:
        result["{{tasks_dir}}"] = str(pathlib.Path(tasks_dir).expanduser().resolve())

    resolved_id = id if id is not None else item_id
    resolved_item_id = item_id if item_id is not None else id
    if resolved_id is not None:
        result["{{id}}"] = str(resolved_id)
    if resolved_item_id is not None:
        result["{{item_id}}"] = str(resolved_item_id)

    if extra:
        for k, v in extra.items():
            if v is not None:
                result[_normalize_var_key(str(k))] = str(v)
    return result


def interpolate_template(text: str, variables: Mapping[str, Any] | None = None) -> str:
    """Substitute `{{var}}` template placeholders in `text` deterministically."""
    if not text or not variables:
        return text
    rendered = text
    for raw_key, raw_value in variables.items():
        if raw_value is None:
            continue
        token = _normalize_var_key(str(raw_key))
        rendered = rendered.replace(token, str(raw_value))
    return rendered


# ---------------------------------------------------------------------------
# ArtifactRef Parsing & Validation
# ---------------------------------------------------------------------------


def parse_artifact_ref(
    raw: str | ArtifactRef,
    *,
    description: str = "",
    allow_bare_file: bool = True,
) -> ArtifactRef:
    """
    Parse and validate a location-agnostic artifact URI (`file://`, `mcp://`, `url://`).

    When `allow_bare_file=True`, bare filesystem paths without a scheme prefix
    (e.g. `docs/requirements.md` or `{{docs_dir}}/plan.md`) are normalized to `file://`.
    """
    if isinstance(raw, ArtifactRef):
        if description and not raw.description:
            return ArtifactRef(
                uri=raw.uri,
                scheme=raw.scheme,
                path_or_target=raw.path_or_target,
                description=description,
            )
        return raw

    text = str(raw).strip()
    if not text:
        raise ArtifactError("Artifact URI must not be empty.")

    if "://" in text:
        scheme_raw, target = text.split("://", 1)
        scheme = scheme_raw.strip().lower()
        if scheme not in SUPPORTED_SCHEMES:
            raise ArtifactError(
                f"Unsupported artifact scheme {scheme!r} in {text!r}; "
                f"expected one of {SUPPORTED_SCHEMES}."
            )
        target = target.strip()
        if not target:
            raise ArtifactError(f"Artifact URI {text!r} is missing its target path/resource.")

        if scheme == "file":
            canonical_uri = f"file://{target}"
            return ArtifactRef(
                uri=canonical_uri,
                scheme="file",
                path_or_target=target,
                description=description,
            )

        if scheme == "mcp":
            if any(ch.isspace() for ch in target):
                raise ArtifactError(f"MCP artifact URI must not contain whitespace: {text!r}")
            segments = [seg for seg in target.split("/") if seg]
            if not segments:
                raise ArtifactError(f"MCP artifact URI must include a server/target: {text!r}")
            canonical_uri = f"mcp://{target}"
            return ArtifactRef(
                uri=canonical_uri,
                scheme="mcp",
                path_or_target=target,
                description=description,
            )

        # scheme == "url"
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ArtifactError(
                f"URL artifact target must be a valid http(s) URL, got {target!r}."
            )
        canonical_uri = f"url://{target}"
        return ArtifactRef(
            uri=canonical_uri,
            scheme="url",
            path_or_target=target,
            description=description,
        )

    if not allow_bare_file:
        raise ArtifactError(
            f"Artifact URI {text!r} must include an explicit scheme ({', '.join(f'{s}://' for s in SUPPORTED_SCHEMES)})."
        )

    return ArtifactRef(
        uri=f"file://{text}",
        scheme="file",
        path_or_target=text,
        description=description,
    )


def resolve_artifact_ref(
    raw: str | ArtifactRef,
    variables: Mapping[str, Any] | None = None,
    *,
    description: str = "",
    allow_bare_file: bool = True,
) -> ArtifactRef:
    """Interpolate template variables and parse into a validated `ArtifactRef`."""
    if isinstance(raw, ArtifactRef):
        desc = description or raw.description
        interpolated = interpolate_template(raw.uri, variables)
        return parse_artifact_ref(interpolated, description=desc, allow_bare_file=allow_bare_file)
    interpolated = interpolate_template(str(raw), variables)
    return parse_artifact_ref(interpolated, description=description, allow_bare_file=allow_bare_file)


# ---------------------------------------------------------------------------
# File Hashing, Glob Resolution & Git Diff Inspection
# ---------------------------------------------------------------------------


def sha256_file(path: pathlib.Path | str) -> str:
    """Return the hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with pathlib.Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _split_glob_base(pattern_path: str, repo_root: pathlib.Path) -> tuple[pathlib.Path, str]:
    """Split a file pattern into `(literal_base_dir, relative_glob_pattern)`."""
    cleaned = pattern_path.replace("\\", "/")
    is_abs = cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":")
    if is_abs:
        # Preserve POSIX root `/` or Windows drive prefix cleanly.
        p = pathlib.Path(cleaned)
        parts = p.parts
        prefix_parts: list[str] = []
        glob_parts: list[str] = []
        hit_glob = False
        for part in parts:
            if not hit_glob and not is_glob(part):
                prefix_parts.append(part)
            else:
                hit_glob = True
                glob_parts.append(part)
        base_dir = pathlib.Path(*prefix_parts) if prefix_parts else pathlib.Path("/")
        rel_pat = "/".join(glob_parts)
        return base_dir.expanduser(), rel_pat

    norm = normalize_pattern(cleaned)
    parts = norm.split("/")
    prefix_parts = []
    glob_parts = []
    hit_glob = False
    for part in parts:
        if not hit_glob and not is_glob(part):
            prefix_parts.append(part)
        else:
            hit_glob = True
            glob_parts.append(part)
    base_dir = repo_root.joinpath(*prefix_parts) if prefix_parts else repo_root
    rel_pat = "/".join(glob_parts)
    return base_dir, rel_pat


def resolve_file_matches(
    ref: ArtifactRef,
    *,
    repo_root: pathlib.Path | str | None = None,
) -> list[pathlib.Path]:
    """
    Resolve a `file://` `ArtifactRef` (concrete path or glob pattern) to sorted matching paths.

    Uses `core.glob_match.path_matches_pattern` for exact segment-aware glob matching.
    """
    if ref.scheme != "file":
        raise ArtifactError(f"resolve_file_matches requires a file:// artifact, got {ref.uri!r}")

    root = pathlib.Path(repo_root).expanduser().resolve() if repo_root is not None else pathlib.Path.cwd().resolve()
    target = ref.path_or_target

    if not is_glob(target):
        p = pathlib.Path(target).expanduser()
        if not p.is_absolute():
            p = root / p
        if p.exists():
            return [p.resolve()]
        return []

    base_dir, rel_pattern = _split_glob_base(target, root)
    if not base_dir.is_dir():
        return []

    matches: list[pathlib.Path] = []
    explicit_git = ".git" in rel_pattern.split("/")
    explicit_worktrees = ".worktrees" in rel_pattern.split("/")

    for dirpath, dirnames, filenames in os.walk(base_dir):
        if not explicit_git and ".git" in dirnames:
            dirnames.remove(".git")
        if not explicit_worktrees and ".worktrees" in dirnames:
            dirnames.remove(".worktrees")
        dirnames.sort()
        filenames.sort()

        current_dir = pathlib.Path(dirpath)
        for fname in filenames:
            candidate = current_dir / fname
            rel_posix = candidate.relative_to(base_dir).as_posix()
            if path_matches_pattern(rel_posix, rel_pattern):
                matches.append(candidate.resolve())

    return sorted(set(matches))


def snapshot_file_hashes(
    refs_or_uris: Iterable[str | ArtifactRef],
    *,
    repo_root: pathlib.Path | str | None = None,
    variables: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Capture a `{resolved_path: sha256_hex}` baseline snapshot for `file://` artifacts."""
    snapshot: dict[str, str] = {}
    for item in refs_or_uris:
        ref = resolve_artifact_ref(item, variables)
        if ref.scheme != "file":
            continue
        for match in resolve_file_matches(ref, repo_root=repo_root):
            if match.is_file():
                snapshot[str(match.resolve())] = sha256_file(match)
    return snapshot


def git_modified_files(
    repo_root: pathlib.Path | str,
    *,
    base_ref: str | None = None,
) -> set[str]:
    """
    Return resolved absolute paths of files modified in Git (working tree + optional `base_ref..HEAD`).

    Returns an empty set if `repo_root` is not inside a Git repository.
    """
    root = pathlib.Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        return set()

    check = subprocess.run(
        ["git", "-c", "core.quotePath=false", "rev-parse", "--show-toplevel"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if check.returncode != 0 or not check.stdout.strip():
        return set()
    toplevel = pathlib.Path(check.stdout.strip()).resolve()

    modified: set[str] = set()

    # 1. Working tree (staged, unstaged, and untracked files)
    status = subprocess.run(
        ["git", "-c", "core.quotePath=false", "status", "--porcelain", "-z", "-uall"],
        cwd=str(toplevel),
        capture_output=True,
        text=True,
    )
    if status.returncode == 0 and status.stdout:
        entries = status.stdout.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            code, rel = entry[:2], entry[3:]
            modified.add(str((toplevel / rel).resolve()))
            if "R" in code or "C" in code:
                if i < len(entries) and entries[i]:
                    modified.add(str((toplevel / entries[i]).resolve()))
                i += 1

    # 2. Committed changes since `base_ref` if requested
    if base_ref:
        diff = subprocess.run(
            ["git", "-c", "core.quotePath=false", "diff", "--name-only", "-z", f"{base_ref}..HEAD"],
            cwd=str(toplevel),
            capture_output=True,
            text=True,
        )
        if diff.returncode == 0 and diff.stdout:
            for rel in diff.stdout.split("\0"):
                if rel:
                    modified.add(str((toplevel / rel).resolve()))

    return modified


# ---------------------------------------------------------------------------
# Attestation Recording & Gate Evaluation
# ---------------------------------------------------------------------------


def record_attestation(
    uri: str | ArtifactRef,
    *,
    actor: str,
    summary: str = "",
    version: str = "",
    attested_at: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    variables: Mapping[str, Any] | None = None,
) -> ArtifactAttestation:
    """Create a validated, immutable `ArtifactAttestation` for an external/MCP, URL, or file artifact."""
    ref = resolve_artifact_ref(uri, variables)
    clean_actor = str(actor).strip()
    if not clean_actor:
        raise ArtifactError("Attestation actor must not be empty.")
    clean_summary = str(summary).strip()
    clean_version = str(version).strip()
    if ref.scheme == "mcp" and not (clean_summary or clean_version):
        raise ArtifactError(
            f"MCP attestation for {ref.uri!r} requires a non-empty summary or version."
        )
    ts = str(attested_at).strip() if attested_at else _utcnow_iso()
    return ArtifactAttestation(
        uri=ref.uri,
        attested_at=ts,
        actor=clean_actor,
        summary=clean_summary,
        version=clean_version,
        metadata=metadata or {},
    )


def _coerce_attestation(item: ArtifactAttestation | Mapping[str, Any]) -> ArtifactAttestation:
    if isinstance(item, ArtifactAttestation):
        return item
    return ArtifactAttestation.from_dict(item)


def _find_matching_attestation(
    ref: ArtifactRef,
    attestations: Sequence[ArtifactAttestation | Mapping[str, Any]],
) -> ArtifactAttestation | None:
    """Return the most recent valid attestation matching `ref`."""
    candidates: list[ArtifactAttestation] = []
    for raw in attestations:
        att = _coerce_attestation(raw)
        if att.uri == ref.uri or att.uri == ref.path_or_target:
            candidates.append(att)
    if not candidates:
        return None
    return candidates[-1]


@dataclass(frozen=True)
class ArtifactGateResult:
    """Structured outcome of evaluating an artifact gate."""

    passed: bool
    gate_type: str
    artifact: ArtifactRef
    reason: str = ""
    matched_paths: tuple[str, ...] = ()
    attestation: ArtifactAttestation | None = None
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "matched_paths", tuple(str(p) for p in self.matched_paths))
        object.__setattr__(self, "details", _freeze_mapping(self.details))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "gate_type": self.gate_type,
            "artifact": self.artifact.to_dict(),
            "reason": self.reason,
            "matched_paths": list(self.matched_paths),
        }
        if self.attestation is not None:
            payload["attestation"] = self.attestation.to_dict()
        if self.details:
            payload["details"] = _unfreeze_value(self.details)
        return payload


def _normalize_modified_paths(
    modified_paths: Iterable[str | pathlib.Path] | None,
    repo_root: pathlib.Path,
) -> set[str]:
    if not modified_paths:
        return set()
    normalized: set[str] = set()
    for raw in modified_paths:
        p = pathlib.Path(str(raw)).expanduser()
        if not p.is_absolute():
            normalized.add(str((repo_root / p).resolve()))
            normalized.add(normalize_pattern(str(raw)))
        else:
            normalized.add(str(p.resolve()))
    return normalized


def verify_artifact_gate(
    ref_or_uri: str | ArtifactRef,
    *,
    gate_type: str = "artifact_exists",
    variables: Mapping[str, Any] | None = None,
    repo_root: pathlib.Path | str | None = None,
    baseline_hashes: Mapping[str, str] | None = None,
    modified_paths: Iterable[str | pathlib.Path] | None = None,
    git_base_ref: str | None = None,
    attestations: Sequence[ArtifactAttestation | Mapping[str, Any]] = (),
    human_approved: bool = False,
    require_human_approval: bool = False,
) -> ArtifactGateResult:
    """
    Evaluate an artifact gate (`artifact_exists`, `artifact_modified`, `artifact_attested`)
    for `file://`, `mcp://`, or `url://` references.
    """
    ref = resolve_artifact_ref(ref_or_uri, variables)
    root = pathlib.Path(repo_root).expanduser().resolve() if repo_root is not None else pathlib.Path.cwd().resolve()

    if ref.scheme == "file":
        if gate_type == "artifact_attested":
            att = _find_matching_attestation(ref, attestations)
            if att is None:
                return ArtifactGateResult(
                    passed=False,
                    gate_type=gate_type,
                    artifact=ref,
                    reason=f"Missing attestation for {ref.uri}.",
                )
            if require_human_approval and not human_approved:
                return ArtifactGateResult(
                    passed=False,
                    gate_type=gate_type,
                    artifact=ref,
                    attestation=att,
                    reason=f"Artifact {ref.uri} is attested but still requires human approval.",
                )
            return ArtifactGateResult(
                passed=True,
                gate_type=gate_type,
                artifact=ref,
                attestation=att,
                reason=f"Artifact {ref.uri} attested by {att.actor}.",
            )

        matches = resolve_file_matches(ref, repo_root=root)
        matched_strs = tuple(str(m) for m in matches)
        if not matches:
            return ArtifactGateResult(
                passed=False,
                gate_type=gate_type,
                artifact=ref,
                reason=f"No files matched {ref.uri}.",
            )

        if gate_type == "artifact_exists":
            return ArtifactGateResult(
                passed=True,
                gate_type=gate_type,
                artifact=ref,
                matched_paths=matched_strs,
                reason=f"Matched {len(matches)} artifact file(s) for {ref.uri}.",
            )

        if gate_type == "artifact_modified":
            explicit_mod = _normalize_modified_paths(modified_paths, root)
            changed: list[str] = []

            for m in matches:
                resolved_str = str(m.resolve())
                # 1. Explicit modified_paths override
                if explicit_mod:
                    rel_match = ""
                    try:
                        rel_match = normalize_pattern(str(m.resolve().relative_to(root)))
                    except ValueError:
                        pass
                    if resolved_str in explicit_mod or (rel_match and rel_match in explicit_mod):
                        changed.append(resolved_str)
                        continue

                # 2. SHA-256 baseline comparison (when baseline was captured)
                if baseline_hashes is not None:
                    if m.is_file():
                        old_hash = baseline_hashes.get(resolved_str)
                        cur_hash = sha256_file(m)
                        if old_hash is None or cur_hash != old_hash:
                            changed.append(resolved_str)
                    continue

            # 3. Git diff/status fallback when no baseline_hashes was supplied, or explicit git_base_ref requested
            if not changed and (
                (baseline_hashes is None and modified_paths is None) or git_base_ref is not None
            ):
                git_mods = git_modified_files(root, base_ref=git_base_ref)
                for m in matches:
                    resolved_str = str(m.resolve())
                    if resolved_str in git_mods:
                        changed.append(resolved_str)

            if changed:
                return ArtifactGateResult(
                    passed=True,
                    gate_type=gate_type,
                    artifact=ref,
                    matched_paths=tuple(changed),
                    reason=f"Detected modification in {len(changed)} artifact file(s) for {ref.uri}.",
                    details={"modified_files": changed},
                )
            return ArtifactGateResult(
                passed=False,
                gate_type=gate_type,
                artifact=ref,
                matched_paths=matched_strs,
                reason=f"Artifact {ref.uri} exists but has not been modified.",
            )

        raise ArtifactError(f"Unsupported artifact gate type: {gate_type!r}")

    if ref.scheme == "mcp":
        att = _find_matching_attestation(ref, attestations)
        if att is None:
            return ArtifactGateResult(
                passed=False,
                gate_type=gate_type,
                artifact=ref,
                reason=f"Missing structured MCP attestation for {ref.uri}.",
            )
        if not att.attested_at or not att.actor or not (att.summary or att.version):
            return ArtifactGateResult(
                passed=False,
                gate_type=gate_type,
                artifact=ref,
                attestation=att,
                reason=(
                    f"Incomplete MCP attestation for {ref.uri}: requires attested_at, "
                    "actor, and summary or version."
                ),
            )
        if require_human_approval and not human_approved:
            return ArtifactGateResult(
                passed=False,
                gate_type=gate_type,
                artifact=ref,
                attestation=att,
                reason=f"MCP artifact {ref.uri} is attested but still awaits human approval.",
            )
        return ArtifactGateResult(
            passed=True,
            gate_type=gate_type,
            artifact=ref,
            attestation=att,
            reason=f"MCP artifact {ref.uri} attested by {att.actor} at {att.attested_at}.",
        )

    # ref.scheme == "url"
    att = _find_matching_attestation(ref, attestations)
    clickable = ref.path_or_target
    details = {"url": clickable}

    if require_human_approval:
        if human_approved:
            return ArtifactGateResult(
                passed=True,
                gate_type=gate_type,
                artifact=ref,
                attestation=att,
                reason=f"URL artifact approved by human: {clickable}",
                details=details,
            )
        return ArtifactGateResult(
            passed=False,
            gate_type=gate_type,
            artifact=ref,
            attestation=att,
            reason=f"URL artifact requires human approval: {clickable}",
            details=details,
        )

    if human_approved or (att is not None and att.attested_at and att.actor):
        return ArtifactGateResult(
            passed=True,
            gate_type=gate_type,
            artifact=ref,
            attestation=att,
            reason=f"URL artifact confirmed: {clickable}",
            details=details,
        )

    return ArtifactGateResult(
        passed=False,
        gate_type=gate_type,
        artifact=ref,
        reason=f"URL artifact awaits confirmation or human approval: {clickable}",
        details=details,
    )
