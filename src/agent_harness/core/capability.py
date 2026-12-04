"""
2D (Model Class x Reasoning Effort) Capability Router, `inherit` Guard,
Mid-Session Drift Gate, and 3-Stage Cognitive Escalation Engine.

Pure Python 3 stdlib, O(1) evaluation (< 1 ms), zero hardcoded vendor SKUs.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, NamedTuple, Sequence

from .ports import DispatchGrant, HarnessError, TaskSpec

# ---------------------------------------------------------------------------
# Constants & Canonical Vocabularies
# ---------------------------------------------------------------------------

MODEL_CLASSES: tuple[str, ...] = ("economy", "standard", "frontier")
EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high")
CAPABILITY_LEVELS: tuple[str, ...] = ("L1", "L2", "L3", "L4", "L5")
LEVEL_RANK: Mapping[str, int] = MappingProxyType(
    {"L1": 1, "L2": 2, "L3": 3, "L4": 4, "L5": 5}
)
RANK_TO_LEVEL: Mapping[int, str] = MappingProxyType(
    {1: "L1", 2: "L2", 3: "L3", 4: "L4", 5: "L5"}
)
DEFAULT_LEGACY_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "trivial": "L1",
        "low": "L2",
        "medium": "L3",
        "high": "L4",
        "critical": "L5",
    }
)

EXIT_OK = 0
EXIT_BLOCKED = 2

CODE_OK = "OK"
CODE_CAPABILITY_INSUFFICIENT = "CAPABILITY_INSUFFICIENT"
CODE_COST_CEILING_EXCEEDED = "COST_CEILING_EXCEEDED"
CODE_INHERIT_UNVERIFIED = "INHERIT_UNVERIFIED"
CODE_SESSION_DRIFT_DETECTED = "SESSION_DRIFT_DETECTED"
CODE_GRANT_EXPIRED = "GRANT_EXPIRED"
CODE_GRANT_INVALID_SIGNATURE = "GRANT_INVALID_SIGNATURE"
CODE_GRANT_TASK_MISMATCH = "GRANT_TASK_MISMATCH"
CODE_GRANT_LEVEL_MISMATCH = "GRANT_LEVEL_MISMATCH"
STATUS_READY = "ready"
STATUS_BLOCKED_BY_CAPABILITY = "blocked_by_capability"

DEFAULT_CONFIG_PATH = pathlib.Path(__file__).resolve().parents[1] / "data" / "capabilities.json"
DEFAULT_LOCAL_PATH = pathlib.Path(__file__).resolve().parents[1] / "data" / "local.json"
DEFAULT_GRANT_TTL_SEC = 120
MAX_GRANT_TTL_SEC = 600

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_UNKNOWN_TOKENS = frozenset({"", "unknown", "none", "null", "unset", "auto"})


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CapabilityConfigError(HarnessError):
    """Raised when capability configuration or overrides are malformed."""


class CapabilityGateError(HarnessError):
    """Raised when a capability or session drift gate rejects an operation."""

    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_BLOCKED) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Helper Utilities
# ---------------------------------------------------------------------------


def _utc_now(now: dt.datetime | None = None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _format_iso(ts: dt.datetime) -> str:
    return _utc_now(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> dt.datetime:
    value = raw.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(value)
    return _utc_now(parsed)


def _parse_bool_env(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize_effort(value: str | None) -> str | None:
    """Normalize reasoning effort to 'low' | 'medium' | 'high', or None if unknown."""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if cleaned in _UNKNOWN_TOKENS:
        return None
    if cleaned in EFFORT_LEVELS:
        return cleaned
    raise ValueError(f"Unsupported reasoning effort: {value!r}")


def normalize_model_class(value: str | None) -> str | None:
    """Normalize model class to 'economy' | 'standard' | 'frontier', or None."""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if cleaned in _UNKNOWN_TOKENS:
        return None
    if cleaned in MODEL_CLASSES:
        return cleaned
    raise ValueError(f"Unsupported model class: {value!r}")


def normalize_capability_level(
    value: str,
    *,
    legacy_aliases: Mapping[str, str] = DEFAULT_LEGACY_ALIASES,
) -> str:
    """Normalize capability level ('L1'..'L5' or legacy effort alias) to 'L1'..'L5'."""
    cleaned = str(value).strip()
    upper = cleaned.upper()
    if upper in LEVEL_RANK:
        return upper
    lower = cleaned.lower()
    if lower in legacy_aliases:
        resolved = str(legacy_aliases[lower]).upper()
        if resolved in LEVEL_RANK:
            return resolved
    raise ValueError(f"Unsupported capability level: {value!r}")


def escalated_level(base_level: str, attempt: int = 1) -> str:
    """Escalate capability level by attempt number (attempt 1 -> +0, 2 -> +1, 3+ -> +2, max L5)."""
    canonical = normalize_capability_level(base_level)
    if attempt < 1:
        attempt = 1
    bump = min(attempt - 1, 2)
    target_rank = min(5, LEVEL_RANK[canonical] + bump)
    return RANK_TO_LEVEL[target_rank]


def parse_session_spec(
    raw: str | None,
    *,
    default_effort: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Parse a live `--session <model>:<effort>` specification.

    Splits from the right so model names containing colons (e.g. `provider:model:high`)
    preserve their full model prefix while extracting a trailing effort token.
    """
    effort_fallback = normalize_effort(default_effort) if default_effort is not None else None
    if raw is None:
        return None, effort_fallback
    text = str(raw).strip()
    if not text or text.lower() in _UNKNOWN_TOKENS:
        return None, effort_fallback

    if ":" in text:
        prefix, suffix = text.rsplit(":", 1)
        suffix_low = suffix.strip().lower()
        if suffix_low in EFFORT_LEVELS:
            model = prefix.strip()
            return (None if model.lower() in _UNKNOWN_TOKENS else model), suffix_low
        if suffix_low in _UNKNOWN_TOKENS:
            model = prefix.strip()
            return (None if model.lower() in _UNKNOWN_TOKENS else model), effort_fallback

    return text, effort_fallback


def _extract_model_and_effort_from_entry(entry: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Extract backend model and optional effort fields from a transcript JSONL record."""
    model: str | None = None
    effort: str | None = None

    containers: list[Mapping[str, Any]] = [entry]
    for nested_key in ("metadata", "response", "usage", "request", "session", "config"):
        sub = entry.get(nested_key)
        if isinstance(sub, Mapping):
            containers.append(sub)

    for container in containers:
        if model is None:
            for key in ("backend_model", "model", "model_id", "modelName"):
                val = container.get(key)
                if isinstance(val, str) and val.strip() and val.strip().lower() not in _UNKNOWN_TOKENS:
                    model = val.strip()
                    break
        if effort is None:
            for key in ("reasoning_effort", "thinking_effort", "effort"):
                val = container.get(key)
                if isinstance(val, str) and val.strip().lower() in EFFORT_LEVELS:
                    effort = val.strip().lower()
                    break
        if model is not None and effort is not None:
            break

    return model, effort


def introspect_transcript_model(
    transcript_path: str | pathlib.Path,
    *,
    max_tail_bytes: int = 65536,
) -> tuple[str | None, str | None]:
    """
    Read the latest backend model (and optional effort) recorded in a JSONL transcript.

    Scans from the tail in binary mode so even multi-megabyte transcripts resolve in < 1 ms.
    Falls back to scanning the full file if the tail chunk contains no model metadata.
    """
    path = pathlib.Path(transcript_path)
    if not path.is_file():
        return None, None

    size = path.stat().st_size
    if size == 0:
        return None, None

    def _scan_lines(raw_bytes: bytes) -> tuple[str | None, str | None]:
        found_model: str | None = None
        found_effort: str | None = None
        for raw_line in reversed(raw_bytes.splitlines()):
            line = raw_line.strip()
            if not line or not line.startswith(b"{"):
                continue
            try:
                parsed = json.loads(line.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, Mapping):
                continue
            m, e = _extract_model_and_effort_from_entry(parsed)
            if found_model is None and m is not None:
                found_model = m
            if found_effort is None and e is not None:
                found_effort = e
            if found_model is not None and found_effort is not None:
                break
        return found_model, found_effort

    with path.open("rb") as fh:
        if size > max_tail_bytes:
            fh.seek(size - max_tail_bytes)
            chunk = fh.read()
            # Drop potentially truncated leading line from seek boundary.
            newline_idx = chunk.find(b"\n")
            if newline_idx != -1:
                chunk = chunk[newline_idx + 1 :]
            model, effort = _scan_lines(chunk)
            if model is not None:
                return model, effort
            fh.seek(0)
            return _scan_lines(fh.read())
        return _scan_lines(fh.read())


def _resolve_transcript_candidate(path: pathlib.Path) -> pathlib.Path | None:
    """Resolve a file or Antigravity brain directory to an existing transcript.jsonl file."""
    expanded = path.expanduser()
    if expanded.is_file():
        return expanded
    if expanded.is_dir():
        for rel in (
            pathlib.Path(".system_generated") / "logs" / "transcript.jsonl",
            pathlib.Path("transcript.jsonl"),
        ):
            candidate = expanded / rel
            if candidate.is_file():
                return candidate
    return None


def _is_safe_conversation_id(conv_id: str) -> bool:
    return bool(conv_id) and "/" not in conv_id and "\\" not in conv_id and conv_id not in (".", "..")


def discover_transcript_path(
    transcript_path: str | pathlib.Path | None = None,
    *,
    conversation_id: str | None = None,
    app_data_dir: str | pathlib.Path | None = None,
    brain_dir: str | pathlib.Path | None = None,
    runtime: str | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path | None:
    """
    Resolve an active conversation `transcript.jsonl` when explicit path, brain dir,
    or conversation environment metadata is provided.

    Never blindly scans unrelated sessions on disk when no transcript, brain directory,
    or conversation identifier is supplied.
    """
    env_map = os.environ if env is None else env
    rt_norm = str(runtime or "").strip().lower()
    allow_antigravity_env = rt_norm in ("", "antigravity", "agy", "generic")

    # 1. Explicit transcript_path argument or HARNESS_TRANSCRIPT_PATH
    direct = transcript_path if transcript_path is not None else env_map.get("HARNESS_TRANSCRIPT_PATH")
    if direct is not None and str(direct).strip():
        return _resolve_transcript_candidate(pathlib.Path(str(direct).strip()))

    # Resolve conversation identifier when supplied
    raw_conv_id = conversation_id
    if not raw_conv_id:
        raw_conv_id = env_map.get("HARNESS_CONVERSATION_ID")
    if not raw_conv_id and allow_antigravity_env:
        raw_conv_id = env_map.get("ANTIGRAVITY_CONVERSATION_ID")
    conv_id = str(raw_conv_id).strip() if raw_conv_id else ""
    if conv_id and not _is_safe_conversation_id(conv_id):
        conv_id = ""

    # 2. Explicit brain / artifact directory (<appDataDir>/brain/<id> or <appDataDir>/brain)
    raw_brain = brain_dir
    if raw_brain is None:
        raw_brain = env_map.get("HARNESS_BRAIN_DIR")
    if raw_brain is None and allow_antigravity_env:
        raw_brain = env_map.get("ANTIGRAVITY_BRAIN_DIR") or env_map.get("ANTIGRAVITY_ARTIFACT_DIR")
    if raw_brain is not None and str(raw_brain).strip():
        bp = pathlib.Path(str(raw_brain).strip()).expanduser()
        found = _resolve_transcript_candidate(bp)
        if found is not None:
            return found
        if conv_id:
            found = _resolve_transcript_candidate(bp / conv_id)
            if found is not None:
                return found

    # 3. Conversation ID under <appDataDir>/brain/<id>/.system_generated/logs/transcript.jsonl
    if conv_id:
        candidate_dirs: list[pathlib.Path] = []
        raw_app_data = app_data_dir
        if raw_app_data is None:
            raw_app_data = env_map.get("HARNESS_APP_DATA_DIR")
        if raw_app_data is None and allow_antigravity_env:
            raw_app_data = env_map.get("ANTIGRAVITY_APP_DATA_DIR") or env_map.get("ANTIGRAVITY_DATA_DIR")

        if raw_app_data is not None and str(raw_app_data).strip():
            base = pathlib.Path(str(raw_app_data).strip()).expanduser()
            candidate_dirs.append(base / "brain" / conv_id)
            candidate_dirs.append(base / conv_id)
        else:
            home_env = env_map.get("HOME")
            home_dir = pathlib.Path(home_env).expanduser() if home_env else pathlib.Path.home()
            candidate_dirs.append(home_dir / ".gemini" / "antigravity-cli" / "brain" / conv_id)
            candidate_dirs.append(home_dir / ".gemini" / "antigravity" / "brain" / conv_id)

        for cand_dir in candidate_dirs:
            found = _resolve_transcript_candidate(cand_dir)
            if found is not None:
                return found

    return None


# ---------------------------------------------------------------------------
# Domain Value Objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MatrixCell:
    """Single cell in the 2D (model_class x reasoning_effort) matrix."""

    model_class: str
    effort: str
    max_level: str
    cost_weight: float

    def __post_init__(self) -> None:
        if self.model_class not in MODEL_CLASSES:
            raise CapabilityConfigError(f"Invalid model_class: {self.model_class!r}")
        if self.effort not in EFFORT_LEVELS:
            raise CapabilityConfigError(f"Invalid effort: {self.effort!r}")
        if self.max_level not in LEVEL_RANK:
            raise CapabilityConfigError(f"Invalid max_level: {self.max_level!r}")
        if self.cost_weight <= 0:
            raise CapabilityConfigError(f"cost_weight must be positive: {self.cost_weight!r}")


@dataclass(frozen=True)
class LevelSpec:
    """Configuration for a semantic capability level (L1..L5)."""

    level: str
    rank: int
    profile: str
    preferred_pairs: tuple[str, ...]
    cost_ceiling: float
    allow_top_tier_standard: bool = False


@dataclass(frozen=True)
class EscalationStageSpec:
    """Configuration for one stage of the 3-stage cognitive escalation ladder."""

    stage: int
    mode: str
    label: str
    level_bump: int
    directives: tuple[str, ...]


@dataclass(frozen=True)
class SelectorSpec:
    """A subagent dispatch selector exposed by the host runtime."""

    name: str
    model_class: str | None = None
    model_hint: str | None = None
    can_override_effort: bool = True
    fixed_effort: str | None = None
    is_inherit: bool = False

    def __post_init__(self) -> None:
        cleaned_name = str(self.name).strip()
        if not cleaned_name:
            raise ValueError("SelectorSpec.name cannot be empty")
        object.__setattr__(self, "name", cleaned_name)
        is_inh = bool(self.is_inherit or cleaned_name.lower() == "inherit")
        object.__setattr__(self, "is_inherit", is_inh)
        if self.model_class is not None:
            object.__setattr__(self, "model_class", normalize_model_class(self.model_class))
        if self.fixed_effort is not None:
            object.__setattr__(self, "fixed_effort", normalize_effort(self.fixed_effort))


class SelectorRecommendation(NamedTuple):
    """Default versionless (selector, effort) recommendation for a runtime and capability level."""

    selector: str
    effort: str


# Built-in versionless subagent selector profiles per runtime (zero hardcoded model versions).
DEFAULT_RUNTIME_SELECTORS: Mapping[str, tuple[SelectorSpec, ...]] = MappingProxyType(
    {
        "claude_code": (
            SelectorSpec(name="haiku", model_class="economy", can_override_effort=True),
            SelectorSpec(name="sonnet", model_class="standard", can_override_effort=True),
            SelectorSpec(name="opus", model_class="frontier", can_override_effort=True),
            SelectorSpec(name="inherit", is_inherit=True, can_override_effort=True),
        ),
        "antigravity": (
            SelectorSpec(
                name="flash_lite",
                model_class="economy",
                can_override_effort=False,
                fixed_effort="low",
            ),
            SelectorSpec(
                name="flash",
                model_class="economy",
                can_override_effort=False,
                fixed_effort="high",
            ),
            SelectorSpec(
                name="pro",
                model_class="standard",
                can_override_effort=False,
                fixed_effort="high",
            ),
            SelectorSpec(name="inherit", is_inherit=True, can_override_effort=False),
        ),
        "generic": (
            SelectorSpec(name="inherit", is_inherit=True, can_override_effort=False),
        ),
    }
)

_RUNTIME_PROFILE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "claude": "claude_code",
        "claude-code": "claude_code",
        "claude_code": "claude_code",
        "antigravity": "antigravity",
        "agy": "antigravity",
    }
)


def _canonical_runtime_profile(runtime: str | None) -> str:
    rt = str(runtime or "generic").strip().lower() or "generic"
    mapped = _RUNTIME_PROFILE_ALIASES.get(rt, rt)
    return mapped if mapped in DEFAULT_RUNTIME_SELECTORS else "generic"


def default_selectors_for_runtime(runtime: str | None) -> tuple[SelectorSpec, ...]:
    """Return the built-in versionless SelectorSpec tuple for a runtime."""
    return DEFAULT_RUNTIME_SELECTORS[_canonical_runtime_profile(runtime)]


@dataclass(frozen=True)
class SessionEnvelope:
    """Live runtime session capabilities used for O(1) dispatch and drift verification."""

    runtime: str = "generic"
    parent_model: str | None = None
    parent_effort: str | None = None
    parent_class: str | None = None
    can_override_effort: bool = True
    selectors: tuple[SelectorSpec, ...] = ()
    top_tier_class: str = "frontier"
    session_source: str = "explicit"
    declared_model: str | None = None

    def __post_init__(self) -> None:
        runtime_norm = str(self.runtime or "generic").strip().lower() or "generic"
        object.__setattr__(self, "runtime", runtime_norm)

        p_model = None if self.parent_model is None else str(self.parent_model).strip()
        if p_model is not None and p_model.lower() in _UNKNOWN_TOKENS:
            p_model = None
        object.__setattr__(self, "parent_model", p_model)

        p_effort = normalize_effort(self.parent_effort) if self.parent_effort is not None else None
        object.__setattr__(self, "parent_effort", p_effort)

        p_class = normalize_model_class(self.parent_class) if self.parent_class is not None else None
        object.__setattr__(self, "parent_class", p_class)

        top_tier = normalize_model_class(self.top_tier_class) or "frontier"
        if top_tier not in ("standard", "frontier"):
            raise ValueError(f"top_tier_class must be 'standard' or 'frontier', got {top_tier!r}")
        object.__setattr__(self, "top_tier_class", top_tier)

        if not self.selectors:
            default_sel = (
                SelectorSpec(
                    name="inherit",
                    is_inherit=True,
                    can_override_effort=False,
                ),
            )
            object.__setattr__(self, "selectors", default_sel)
        else:
            object.__setattr__(self, "selectors", tuple(self.selectors))


@dataclass(frozen=True)
class CapabilityDecision:
    """Result of evaluating capability and cost gates for a task dispatch."""

    allowed: bool
    exit_code: int
    code: str
    status: str
    task_id: str
    required_level: str
    effective_level: str
    selector: str | None = None
    resolved_class: str | None = None
    resolved_effort: str | None = None
    cost_weight: float | None = None
    cost_ceiling: float = 0.0
    allow_overcost: bool = False
    used_inherit: bool = False
    grant: DispatchGrant | None = None
    reason: str = ""
    rejected_candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "exit_code": self.exit_code,
            "code": self.code,
            "status": self.status,
            "task_id": self.task_id,
            "required_level": self.required_level,
            "effective_level": self.effective_level,
            "selector": self.selector,
            "resolved_class": self.resolved_class,
            "resolved_effort": self.resolved_effort,
            "cost_weight": self.cost_weight,
            "cost_ceiling": self.cost_ceiling,
            "allow_overcost": self.allow_overcost,
            "used_inherit": self.used_inherit,
            "grant": self.grant.to_dict() if self.grant is not None else None,
            "reason": self.reason,
            "rejected_candidates": list(self.rejected_candidates),
        }


@dataclass(frozen=True)
class GrantVerificationResult:
    """Outcome of verifying a signed DispatchGrant against live session state."""

    valid: bool
    exit_code: int
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "exit_code": self.exit_code,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class EscalationPlan:
    """Concrete 3-stage cognitive escalation brief effective on multi- and single-model runtimes."""

    attempt: int
    stage: int
    mode: str
    label: str
    base_level: str
    effective_level: str
    directives: tuple[str, ...]
    prompt_block: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "stage": self.stage,
            "mode": self.mode,
            "label": self.label,
            "base_level": self.base_level,
            "effective_level": self.effective_level,
            "directives": list(self.directives),
            "prompt_block": self.prompt_block,
        }


# ---------------------------------------------------------------------------
# Pre-Indexed Configuration Container
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapabilityConfig:
    """Immutable, pre-indexed capability configuration for O(1) routing."""

    schema_version: int
    levels: Mapping[str, LevelSpec]
    matrix: Mapping[tuple[str, str], MatrixCell]
    legacy_aliases: Mapping[str, str]
    default_class: str
    precedence: tuple[str, ...]
    family_tokens: Mapping[str, frozenset[str]]
    exact_model_overrides: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    glob_model_overrides: tuple[tuple[str, str], ...] = ()
    selector_overrides: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    top_tier_class: str = "frontier"
    grant_ttl_sec: int = DEFAULT_GRANT_TTL_SEC
    max_grant_ttl_sec: int = MAX_GRANT_TTL_SEC
    escalation_stages: Mapping[int, EscalationStageSpec] = field(
        default_factory=lambda: MappingProxyType({})
    )


def _parse_model_overrides_env(raw: str | None) -> dict[str, str]:
    if not raw or not raw.strip():
        return {}
    text = raw.strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise CapabilityConfigError("HARNESS_MODEL_OVERRIDES JSON must be an object")
        return {str(k).strip().lower(): str(v).strip().lower() for k, v in parsed.items()}

    result: dict[str, str] = {}
    for pair in text.split(","):
        item = pair.strip()
        if not item:
            continue
        if "=" not in item:
            raise CapabilityConfigError(f"Invalid HARNESS_MODEL_OVERRIDES entry: {item!r}")
        key, val = item.split("=", 1)
        result[key.strip().lower()] = val.strip().lower()
    return result


def load_capability_config(
    config_path: str | pathlib.Path | None = None,
    *,
    local_path: str | pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
) -> CapabilityConfig:
    """Load `.harness/capabilities.json` merged with optional `.harness/local.json` and env overrides."""
    env_map = os.environ if env is None else env
    cfg_file = pathlib.Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    if not cfg_file.is_file():
        raise CapabilityConfigError(f"Capability config not found: {cfg_file}")

    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise CapabilityConfigError("capabilities.json root must be a JSON object")

    schema_version = int(raw.get("schema_version", 2))

    # Parse legacy aliases
    raw_aliases = raw.get("legacy_aliases") or dict(DEFAULT_LEGACY_ALIASES)
    legacy_aliases = MappingProxyType(
        {str(k).strip().lower(): str(v).strip().upper() for k, v in raw_aliases.items()}
    )

    # Parse levels
    levels_dict: dict[str, LevelSpec] = {}
    raw_levels = raw.get("levels")
    if not isinstance(raw_levels, Mapping):
        raise CapabilityConfigError("capabilities.json missing 'levels' mapping")
    for lvl in CAPABILITY_LEVELS:
        entry = raw_levels.get(lvl)
        if not isinstance(entry, Mapping):
            raise CapabilityConfigError(f"capabilities.json missing level {lvl!r}")
        levels_dict[lvl] = LevelSpec(
            level=lvl,
            rank=int(entry.get("rank", LEVEL_RANK[lvl])),
            profile=str(entry.get("profile", lvl)),
            preferred_pairs=tuple(str(p) for p in (entry.get("preferred_pairs") or ())),
            cost_ceiling=float(entry["cost_ceiling"]),
            allow_top_tier_standard=bool(entry.get("allow_top_tier_standard", False)),
        )

    # Parse 3x3 matrix
    matrix_dict: dict[tuple[str, str], MatrixCell] = {}
    raw_matrix = raw.get("matrix")
    if not isinstance(raw_matrix, Mapping):
        raise CapabilityConfigError("capabilities.json missing 'matrix' mapping")
    for m_cls in MODEL_CLASSES:
        for eff in EFFORT_LEVELS:
            key = f"{m_cls}:{eff}"
            cell_raw = raw_matrix.get(key)
            if not isinstance(cell_raw, Mapping):
                raise CapabilityConfigError(f"capabilities.json missing matrix cell {key!r}")
            matrix_dict[(m_cls, eff)] = MatrixCell(
                model_class=m_cls,
                effort=eff,
                max_level=normalize_capability_level(
                    str(cell_raw["max_level"]), legacy_aliases=legacy_aliases
                ),
                cost_weight=float(cell_raw["cost_weight"]),
            )

    # Parse heuristic classifier
    raw_classifier = raw.get("classifier") or {}
    default_class = normalize_model_class(str(raw_classifier.get("default_class", "standard"))) or "standard"
    raw_prec = raw_classifier.get("precedence") or ["economy", "frontier", "standard"]
    precedence = tuple(normalize_model_class(str(c)) or "standard" for c in raw_prec)
    raw_tokens = raw_classifier.get("family_tokens") or {}
    family_tokens: dict[str, frozenset[str]] = {}
    for m_cls in MODEL_CLASSES:
        toks = raw_tokens.get(m_cls) or ()
        family_tokens[m_cls] = frozenset(str(t).strip().lower() for t in toks if str(t).strip())

    # Parse grant settings
    raw_grant = raw.get("grant") or {}
    max_grant_ttl_sec = int(raw_grant.get("max_ttl_sec", MAX_GRANT_TTL_SEC))
    grant_ttl_sec = int(raw_grant.get("default_ttl_sec", DEFAULT_GRANT_TTL_SEC))

    # Parse escalation stages
    raw_esc = (raw.get("escalation") or {}).get("stages") or ()
    escalation_stages: dict[int, EscalationStageSpec] = {}
    for item in raw_esc:
        if not isinstance(item, Mapping):
            continue
        stage_num = int(item["stage"])
        escalation_stages[stage_num] = EscalationStageSpec(
            stage=stage_num,
            mode=str(item["mode"]),
            label=str(item["label"]),
            level_bump=int(item.get("level_bump", stage_num - 1)),
            directives=tuple(str(d) for d in (item.get("directives") or ())),
        )
    if not {1, 2, 3}.issubset(escalation_stages):
        raise CapabilityConfigError("capabilities.json must define escalation stages 1, 2, and 3")

    # Merge local override file (.harness/local.json or HARNESS_LOCAL_CONFIG)
    local_override_path: pathlib.Path | None = None
    if local_path is not None:
        local_override_path = pathlib.Path(local_path)
    elif env_map.get("HARNESS_LOCAL_CONFIG"):
        local_override_path = pathlib.Path(env_map["HARNESS_LOCAL_CONFIG"])
    elif DEFAULT_LOCAL_PATH.is_file():
        local_override_path = DEFAULT_LOCAL_PATH

    exact_overrides: dict[str, str] = {}
    glob_overrides: list[tuple[str, str]] = []
    selector_overrides: dict[str, dict[str, dict[str, Any]]] = {}
    top_tier_class = "frontier"

    if local_override_path is not None and local_override_path.is_file():
        local_raw = json.loads(local_override_path.read_text(encoding="utf-8"))
        if not isinstance(local_raw, Mapping):
            raise CapabilityConfigError(f"Local override file must contain a JSON object: {local_override_path}")
        cap_section = local_raw.get("capability")
        section = cap_section if isinstance(cap_section, Mapping) else local_raw

        for pat, cls_val in (section.get("model_overrides") or {}).items():
            cls_norm = normalize_model_class(str(cls_val))
            if cls_norm is None:
                raise CapabilityConfigError(f"Invalid model_override class for {pat!r}: {cls_val!r}")
            pat_low = str(pat).strip().lower()
            if any(ch in pat_low for ch in ("*", "?", "[")):
                glob_overrides.append((pat_low, cls_norm))
            else:
                exact_overrides[pat_low] = cls_norm

        for rt, sel_map in (section.get("selector_overrides") or {}).items():
            if not isinstance(sel_map, Mapping):
                continue
            rt_low = str(rt).strip().lower()
            selector_overrides[rt_low] = {}
            for sel_name, spec in sel_map.items():
                if isinstance(spec, Mapping):
                    selector_overrides[rt_low][str(sel_name).strip()] = dict(spec)

        if section.get("top_tier_class"):
            top_tier_class = normalize_model_class(str(section["top_tier_class"])) or "frontier"

        for lvl_key, ceil_val in (section.get("cost_ceilings") or {}).items():
            lvl_norm = normalize_capability_level(str(lvl_key), legacy_aliases=legacy_aliases)
            old = levels_dict[lvl_norm]
            levels_dict[lvl_norm] = LevelSpec(
                level=old.level,
                rank=old.rank,
                profile=old.profile,
                preferred_pairs=old.preferred_pairs,
                cost_ceiling=float(ceil_val),
                allow_top_tier_standard=old.allow_top_tier_standard,
            )

        if section.get("grant_ttl_sec") is not None:
            grant_ttl_sec = int(section["grant_ttl_sec"])

    # Merge env overrides (highest precedence)
    for pat, cls_val in _parse_model_overrides_env(env_map.get("HARNESS_MODEL_OVERRIDES")).items():
        cls_norm = normalize_model_class(cls_val)
        if cls_norm is None:
            raise CapabilityConfigError(f"Invalid HARNESS_MODEL_OVERRIDES class for {pat!r}: {cls_val!r}")
        if any(ch in pat for ch in ("*", "?", "[")):
            glob_overrides.append((pat, cls_norm))
        else:
            exact_overrides[pat] = cls_norm

    if env_map.get("HARNESS_TOP_TIER_CLASS"):
        top_tier_class = normalize_model_class(env_map["HARNESS_TOP_TIER_CLASS"]) or "frontier"

    if env_map.get("HARNESS_GRANT_TTL_SEC"):
        grant_ttl_sec = int(env_map["HARNESS_GRANT_TTL_SEC"])

    if top_tier_class not in ("standard", "frontier"):
        raise CapabilityConfigError(f"top_tier_class must be 'standard' or 'frontier', got {top_tier_class!r}")

    grant_ttl_sec = max(1, min(grant_ttl_sec, max_grant_ttl_sec))

    return CapabilityConfig(
        schema_version=schema_version,
        levels=MappingProxyType(levels_dict),
        matrix=MappingProxyType(matrix_dict),
        legacy_aliases=legacy_aliases,
        default_class=default_class,
        precedence=precedence,
        family_tokens=MappingProxyType(family_tokens),
        exact_model_overrides=MappingProxyType(exact_overrides),
        glob_model_overrides=tuple(glob_overrides),
        selector_overrides=MappingProxyType(
            {
                rt: MappingProxyType({s: MappingProxyType(d) for s, d in sm.items()})
                for rt, sm in selector_overrides.items()
            }
        ),
        top_tier_class=top_tier_class,
        grant_ttl_sec=grant_ttl_sec,
        max_grant_ttl_sec=max_grant_ttl_sec,
        escalation_stages=MappingProxyType(escalation_stages),
    )


# ---------------------------------------------------------------------------
# Session Envelope Builder
# ---------------------------------------------------------------------------


def build_session_envelope(
    *,
    runtime: str = "generic",
    session_spec: str | None = None,
    parent_model: str | None = None,
    parent_effort: str | None = None,
    selectors: Sequence[SelectorSpec] | None = None,
    can_override_effort: bool | None = None,
    top_tier_class: str | None = None,
    transcript_path: str | pathlib.Path | None = None,
    conversation_id: str | None = None,
    app_data_dir: str | pathlib.Path | None = None,
    brain_dir: str | pathlib.Path | None = None,
    prefer_transcript: bool = True,
    config: CapabilityConfig | None = None,
    env: Mapping[str, str] | None = None,
) -> SessionEnvelope:
    """
    Build a normalized live SessionEnvelope from CLI flags, env vars, and optional transcript.

    When `selectors` is omitted, populates the built-in versionless `DEFAULT_RUNTIME_SELECTORS`
    profile for the target runtime, merged with any `selector_overrides` from `.harness/local.json`.
    When a transcript path is provided or auto-discovered and `prefer_transcript=True`, the observed
    backend model from the transcript overrides a stale UI/CLI declared model while recording
    `declared_model`.
    """
    env_map = os.environ if env is None else env
    cfg = config if config is not None else load_capability_config(env=env_map)

    rt_norm = str(runtime or "generic").strip().lower() or "generic"
    profile_key = _canonical_runtime_profile(rt_norm)

    effective_session_spec = session_spec if session_spec is not None else env_map.get("HARNESS_SESSION")
    env_effort = env_map.get("HARNESS_SESSION_EFFORT")
    spec_model, spec_effort = parse_session_spec(effective_session_spec, default_effort=env_effort)

    resolved_model = parent_model if parent_model is not None else (spec_model or env_map.get("HARNESS_SESSION_MODEL"))
    resolved_effort = parent_effort if parent_effort is not None else spec_effort
    source = "explicit" if (session_spec is not None or parent_model is not None) else "env"
    declared_model = resolved_model

    t_path = discover_transcript_path(
        transcript_path,
        conversation_id=conversation_id,
        app_data_dir=app_data_dir,
        brain_dir=brain_dir,
        runtime=rt_norm,
        env=env_map,
    )
    if t_path is not None:
        t_model, t_effort = introspect_transcript_model(t_path)
        if t_model is not None and (prefer_transcript or not resolved_model):
            resolved_model = t_model
            source = "transcript"
        if t_effort is not None and (prefer_transcript or not resolved_effort):
            resolved_effort = t_effort

    rt_overrides = (
        cfg.selector_overrides.get(rt_norm)
        or cfg.selector_overrides.get(profile_key)
        or ({} if profile_key != "generic" else cfg.selector_overrides.get("generic", {}))
    )

    using_defaults = selectors is None
    base_selectors: Sequence[SelectorSpec] = (
        DEFAULT_RUNTIME_SELECTORS[profile_key] if using_defaults else selectors
    )

    resolved_selectors: list[SelectorSpec] = []
    seen_names: set[str] = set()
    for sel in base_selectors:
        seen_names.add(sel.name)
        override = rt_overrides.get(sel.name)
        if override:
            resolved_selectors.append(
                SelectorSpec(
                    name=sel.name,
                    model_class=override["model_class"] if "model_class" in override else sel.model_class,
                    model_hint=override["model_hint"] if "model_hint" in override else sel.model_hint,
                    can_override_effort=bool(override.get("can_override_effort", sel.can_override_effort)),
                    fixed_effort=override["fixed_effort"] if "fixed_effort" in override else sel.fixed_effort,
                    is_inherit=bool(override.get("is_inherit", sel.is_inherit)),
                )
            )
        else:
            resolved_selectors.append(sel)

    if using_defaults:
        for sel_name, override in rt_overrides.items():
            if sel_name in seen_names:
                continue
            resolved_selectors.append(
                SelectorSpec(
                    name=sel_name,
                    model_class=override.get("model_class"),
                    model_hint=override.get("model_hint"),
                    can_override_effort=bool(override.get("can_override_effort", True)),
                    fixed_effort=override.get("fixed_effort"),
                    is_inherit=bool(override.get("is_inherit", sel_name.lower() == "inherit")),
                )
            )

    effective_top_tier = top_tier_class if top_tier_class is not None else cfg.top_tier_class
    effective_can_override = (
        (profile_key != "antigravity") if can_override_effort is None else bool(can_override_effort)
    )

    return SessionEnvelope(
        runtime=rt_norm,
        parent_model=resolved_model,
        parent_effort=resolved_effort,
        can_override_effort=effective_can_override,
        selectors=tuple(resolved_selectors),
        top_tier_class=effective_top_tier,
        session_source=source,
        declared_model=declared_model,
    )


def _preferred_effort_for_level(level: str, cfg: CapabilityConfig) -> str:
    spec = cfg.levels[level]
    for pair in spec.preferred_pairs:
        if ":" in pair:
            _, eff = pair.rsplit(":", 1)
            norm = normalize_effort(eff)
            if norm is not None:
                return norm
    return "medium"


def default_selector_for_level(
    runtime: str,
    level: str,
    config: CapabilityConfig | None = None,
    *,
    attempt: int = 1,
    env: Mapping[str, str] | None = None,
) -> SelectorRecommendation:
    """
    Return the optimal versionless `(selector, effort)` recommendation for a runtime and level
    even when live `--session` metadata is omitted (e.g. for `status` tables and legacy callers).

    Uses `DEFAULT_RUNTIME_SELECTORS` (merged with any `.harness/local.json` `selector_overrides`)
    and the 2D capability matrix from `capabilities.json`. Falls back to `("inherit", effort)`
    when no explicit runtime selector satisfies the target level within budget.
    """
    env_map = os.environ if env is None else env
    cfg = config if config is not None else load_capability_config(env=env_map)

    base_level = normalize_capability_level(level, legacy_aliases=cfg.legacy_aliases)
    eff_level = escalated_level(base_level, attempt)
    preferred_effort = _preferred_effort_for_level(eff_level, cfg)

    empty_env: Mapping[str, str] = {}
    session = build_session_envelope(
        runtime=runtime,
        config=cfg,
        env=empty_env,
    )
    router = CapabilityRouter(cfg, secret=b"default-selector-eval", env=empty_env)
    decision = router.evaluate_dispatch(
        eff_level,
        session,
        task_id="DEFAULT",
        escalate_level=False,
        allow_overcost=False,
    )
    if decision.allowed and decision.selector and decision.resolved_effort:
        return SelectorRecommendation(decision.selector, decision.resolved_effort)

    if any(sel.is_inherit for sel in session.selectors):
        return SelectorRecommendation("inherit", preferred_effort)

    overcost_decision = router.evaluate_dispatch(
        eff_level,
        session,
        task_id="DEFAULT",
        escalate_level=False,
        allow_overcost=True,
    )
    if overcost_decision.allowed and overcost_decision.selector and overcost_decision.resolved_effort:
        return SelectorRecommendation(overcost_decision.selector, overcost_decision.resolved_effort)

    return SelectorRecommendation("inherit", preferred_effort)


# ---------------------------------------------------------------------------
# 2D Capability Router & Drift Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _EvaluatedCandidate:
    selector: str
    is_inherit: bool
    model_class: str
    effort: str
    max_level: str
    cost_weight: float


class CapabilityRouter:
    """
    O(1) (< 1 ms) 2D Capability x Effort Router, strict `inherit` guard,
    mid-session drift gate, and 3-stage cognitive escalation generator.
    """

    def __init__(
        self,
        config: CapabilityConfig | None = None,
        *,
        secret: bytes | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        env_map = os.environ if env is None else env
        self.config = config if config is not None else load_capability_config(env=env_map)
        if secret is not None:
            self._secret = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        elif env_map.get("HARNESS_GRANT_SECRET"):
            self._secret = env_map["HARNESS_GRANT_SECRET"].encode("utf-8")
        else:
            self._secret = secrets.token_bytes(32)

    # -- Classification & Matrix Lookup (O(1)) ------------------------------

    def classify_model(self, model: str | None) -> str | None:
        """
        Classify a raw model identifier into 'economy' | 'standard' | 'frontier' in O(1).

        Precedence:
        1. Exact / glob local or env overrides
        2. Direct canonical class names ('economy', 'standard', 'frontier')
        3. Heuristic family-token lookup (economy -> frontier -> standard)
        4. Default class ('standard')
        """
        if model is None:
            return None
        cleaned = str(model).strip().lower()
        if cleaned in _UNKNOWN_TOKENS or cleaned == "inherit":
            return None

        # 1. Local/env overrides
        exact = self.config.exact_model_overrides.get(cleaned)
        if exact is not None:
            return exact
        for pattern, target_class in self.config.glob_model_overrides:
            if fnmatch.fnmatchcase(cleaned, pattern):
                return target_class

        # 2. Direct canonical class name
        if cleaned in MODEL_CLASSES:
            return cleaned

        # 3. Heuristic family-token match
        tokens = [t for t in _TOKEN_SPLIT_RE.split(cleaned) if t]
        token_set = set(tokens)
        for cls_name in self.config.precedence:
            if token_set & self.config.family_tokens[cls_name]:
                return cls_name

        # 4. Default class
        return self.config.default_class

    def cell_capability(
        self,
        model_class: str,
        effort: str,
        *,
        top_tier_class: str | None = None,
    ) -> tuple[str, float]:
        """Return (max_achieved_level, cost_weight) for a (model_class, effort) cell in O(1)."""
        cell = self.config.matrix[(model_class, effort)]
        effective_top = top_tier_class if top_tier_class is not None else self.config.top_tier_class
        max_level = cell.max_level
        if (
            model_class == "standard"
            and effort == "high"
            and effective_top == "standard"
            and self.config.levels["L5"].allow_top_tier_standard
        ):
            max_level = "L5"
        return max_level, cell.cost_weight

    # -- Session Fingerprint & Signed Grants --------------------------------

    def resolve_parent_pair(self, session: SessionEnvelope) -> tuple[str | None, str | None]:
        """Resolve the parent session's canonical (model_class, effort) pair."""
        parent_class = session.parent_class
        if parent_class is None:
            parent_class = self.classify_model(session.parent_model)
        return parent_class, session.parent_effort

    def session_fingerprint(self, session: SessionEnvelope) -> str:
        """Compute a deterministic SHA-256 fingerprint of the live session envelope."""
        parent_class, parent_effort = self.resolve_parent_pair(session)
        selector_rows = sorted(
            (
                sel.name,
                sel.is_inherit,
                sel.model_class or (None if sel.is_inherit else self.classify_model(sel.model_hint or sel.name)),
                sel.fixed_effort,
                sel.can_override_effort,
            )
            for sel in session.selectors
        )
        payload = {
            "runtime": session.runtime,
            "parent_model": (session.parent_model or "").lower(),
            "parent_class": parent_class or "unknown",
            "parent_effort": parent_effort or "unknown",
            "can_override_effort": bool(session.can_override_effort),
            "top_tier_class": session.top_tier_class,
            "selectors": selector_rows,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _sign_grant_fields(self, grant: DispatchGrant, secret: bytes) -> str:
        body = grant.to_dict()
        body.pop("signature", None)
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(secret, canonical, hashlib.sha256).hexdigest()

    def _resolve_secret(self, secret: bytes | str | None) -> bytes:
        if secret is None:
            return self._secret
        return secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)

    def issue_grant(
        self,
        *,
        task_id: str,
        required_level: str,
        resolved_class: str,
        resolved_effort: str,
        selector: str,
        session: SessionEnvelope,
        allow_overcost: bool = False,
        reason: str = "",
        ttl_sec: int | None = None,
        now: dt.datetime | None = None,
        secret: bytes | str | None = None,
    ) -> DispatchGrant:
        """Issue a short-lived HMAC-SHA256 signed DispatchGrant bound to the live session."""
        issued_dt = _utc_now(now)
        eff_ttl = self.config.grant_ttl_sec if ttl_sec is None else int(ttl_sec)
        eff_ttl = max(1, min(eff_ttl, self.config.max_grant_ttl_sec))
        expires_dt = issued_dt + dt.timedelta(seconds=eff_ttl)

        fingerprint = self.session_fingerprint(session)
        grant_id = f"gr_{secrets.token_hex(8)}"
        unsigned = DispatchGrant(
            grant_id=grant_id,
            task_id=task_id,
            required_level=required_level,
            resolved_class=resolved_class,
            resolved_effort=resolved_effort,
            selector=selector,
            session_fingerprint=fingerprint,
            issued_at=_format_iso(issued_dt),
            expires_at=_format_iso(expires_dt),
            allow_overcost=allow_overcost,
            signature="",
            reason=reason,
        )
        sig = self._sign_grant_fields(unsigned, self._resolve_secret(secret))
        return DispatchGrant(
            grant_id=unsigned.grant_id,
            task_id=unsigned.task_id,
            required_level=unsigned.required_level,
            resolved_class=unsigned.resolved_class,
            resolved_effort=unsigned.resolved_effort,
            selector=unsigned.selector,
            session_fingerprint=unsigned.session_fingerprint,
            issued_at=unsigned.issued_at,
            expires_at=unsigned.expires_at,
            allow_overcost=unsigned.allow_overcost,
            signature=sig,
            reason=unsigned.reason,
        )

    def verify_grant(
        self,
        grant: DispatchGrant,
        live_session: SessionEnvelope,
        *,
        task_id: str | None = None,
        required_level: str | None = None,
        now: dt.datetime | None = None,
        secret: bytes | str | None = None,
    ) -> GrantVerificationResult:
        """
        Verify a DispatchGrant in < 1 ms against signature, TTL, task/level, and live session drift.

        Any mid-session model or effort change alters the live session fingerprint and immediately
        invalidates prior grants with `SESSION_DRIFT_DETECTED`.
        """
        key = self._resolve_secret(secret)
        expected_sig = self._sign_grant_fields(grant, key)
        if not grant.signature or not hmac.compare_digest(expected_sig, grant.signature):
            return GrantVerificationResult(
                valid=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_GRANT_INVALID_SIGNATURE,
                message="Dispatch grant signature verification failed.",
            )

        current_time = _utc_now(now)
        try:
            expires_dt = _parse_iso(grant.expires_at)
        except ValueError:
            return GrantVerificationResult(
                valid=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_GRANT_EXPIRED,
                message=f"Malformed grant expires_at timestamp: {grant.expires_at!r}",
            )
        if current_time > expires_dt:
            return GrantVerificationResult(
                valid=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_GRANT_EXPIRED,
                message=f"Dispatch grant {grant.grant_id} expired at {grant.expires_at}.",
            )

        if task_id is not None and grant.task_id != task_id:
            return GrantVerificationResult(
                valid=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_GRANT_TASK_MISMATCH,
                message=f"Grant task_id {grant.task_id!r} does not match {task_id!r}.",
            )

        if required_level is not None:
            req_norm = normalize_capability_level(
                required_level, legacy_aliases=self.config.legacy_aliases
            )
            grant_lvl = normalize_capability_level(
                grant.required_level, legacy_aliases=self.config.legacy_aliases
            )
            if LEVEL_RANK[grant_lvl] < LEVEL_RANK[req_norm]:
                return GrantVerificationResult(
                    valid=False,
                    exit_code=EXIT_BLOCKED,
                    code=CODE_GRANT_LEVEL_MISMATCH,
                    message=f"Grant level {grant_lvl} is below required level {req_norm}.",
                )

        live_fp = self.session_fingerprint(live_session)
        if not hmac.compare_digest(live_fp, grant.session_fingerprint):
            return GrantVerificationResult(
                valid=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_SESSION_DRIFT_DETECTED,
                message=(
                    "Mid-session model or effort drift detected: live session fingerprint "
                    "no longer matches dispatch grant."
                ),
            )

        if grant.selector.lower() == "inherit":
            p_class, p_effort = self.resolve_parent_pair(live_session)
            if p_class is None or p_effort is None:
                return GrantVerificationResult(
                    valid=False,
                    exit_code=EXIT_BLOCKED,
                    code=CODE_INHERIT_UNVERIFIED,
                    message="Cannot verify inherit dispatch without known parent model and effort.",
                )

        return GrantVerificationResult(
            valid=True,
            exit_code=EXIT_OK,
            code=CODE_OK,
            message="Dispatch grant verified against live session.",
        )

    # -- Dispatch Evaluation & Cost Optimization (O(1)) ---------------------

    def _enumerate_candidates(
        self,
        session: SessionEnvelope,
    ) -> tuple[list[_EvaluatedCandidate], list[str], bool]:
        """Expand all selector x reachable-effort candidates for a session envelope."""
        candidates: list[_EvaluatedCandidate] = []
        rejected: list[str] = []
        saw_unverified_inherit = False

        parent_class, parent_effort = self.resolve_parent_pair(session)

        for sel in session.selectors:
            if sel.is_inherit:
                if parent_class is None or parent_effort is None:
                    saw_unverified_inherit = True
                    rejected.append(
                        f"{sel.name}: rejected ({CODE_INHERIT_UNVERIFIED}: "
                        f"parent_model={session.parent_model!r}, parent_effort={session.parent_effort!r})"
                    )
                    continue
                max_lvl, cost = self.cell_capability(
                    parent_class, parent_effort, top_tier_class=session.top_tier_class
                )
                candidates.append(
                    _EvaluatedCandidate(
                        selector=sel.name,
                        is_inherit=True,
                        model_class=parent_class,
                        effort=parent_effort,
                        max_level=max_lvl,
                        cost_weight=cost,
                    )
                )
                continue

            sel_class = sel.model_class or self.classify_model(sel.model_hint or sel.name)
            if sel_class is None:
                rejected.append(f"{sel.name}: rejected (unclassified selector)")
                continue

            if sel.fixed_effort is not None:
                efforts: tuple[str, ...] = (sel.fixed_effort,)
            elif sel.can_override_effort and session.can_override_effort:
                efforts = EFFORT_LEVELS
            elif parent_effort is not None:
                efforts = (parent_effort,)
            else:
                rejected.append(
                    f"{sel.name}: rejected (effort locked and parent_effort unknown)"
                )
                continue

            for eff in efforts:
                max_lvl, cost = self.cell_capability(
                    sel_class, eff, top_tier_class=session.top_tier_class
                )
                candidates.append(
                    _EvaluatedCandidate(
                        selector=sel.name,
                        is_inherit=False,
                        model_class=sel_class,
                        effort=eff,
                        max_level=max_lvl,
                        cost_weight=cost,
                    )
                )

        return candidates, rejected, saw_unverified_inherit

    def evaluate_dispatch(
        self,
        task_or_level: TaskSpec | str,
        session: SessionEnvelope,
        *,
        task_id: str | None = None,
        attempt: int = 1,
        escalate_level: bool = True,
        allow_overcost: bool = False,
        cost_ceiling_override: float | None = None,
        grant_ttl_sec: int | None = None,
        now: dt.datetime | None = None,
        secret: bytes | str | None = None,
    ) -> CapabilityDecision:
        """
        Evaluate capability floor, cost ceiling, and `inherit` guard in O(1) (< 1 ms).

        Returns a `CapabilityDecision` with a signed `DispatchGrant` when allowed,
        or a deterministic blocked decision (`exit_code=2`, `status='blocked_by_capability'`)
        when capability is insufficient, `inherit` is unverified, or cost exceeds ceiling.
        """
        if isinstance(task_or_level, TaskSpec):
            resolved_task_id = task_id or task_or_level.id
            base_level = normalize_capability_level(
                task_or_level.capability, legacy_aliases=self.config.legacy_aliases
            )
            meta_ceiling = task_or_level.metadata.get("cost_ceiling")
            if cost_ceiling_override is None and meta_ceiling is not None:
                cost_ceiling_override = float(meta_ceiling)
        else:
            resolved_task_id = task_id or "UNKNOWN"
            base_level = normalize_capability_level(
                str(task_or_level), legacy_aliases=self.config.legacy_aliases
            )

        effective_level = escalated_level(base_level, attempt) if escalate_level else base_level
        level_spec = self.config.levels[effective_level]
        required_rank = level_spec.rank
        ceiling = (
            float(cost_ceiling_override)
            if cost_ceiling_override is not None
            else level_spec.cost_ceiling
        )

        candidates, rejected, saw_unverified_inherit = self._enumerate_candidates(session)

        sufficient_in_budget: list[_EvaluatedCandidate] = []
        sufficient_over_budget: list[_EvaluatedCandidate] = []
        best_insufficient: _EvaluatedCandidate | None = None

        for cand in candidates:
            cand_rank = LEVEL_RANK[cand.max_level]
            if cand_rank >= required_rank:
                if cand.cost_weight <= ceiling:
                    sufficient_in_budget.append(cand)
                else:
                    sufficient_over_budget.append(cand)
                    rejected.append(
                        f"{cand.selector}({cand.model_class}:{cand.effort}): "
                        f"cost {cand.cost_weight:g} > {effective_level} ceiling {ceiling:g}"
                    )
            else:
                rejected.append(
                    f"{cand.selector}({cand.model_class}:{cand.effort}): "
                    f"reaches {cand.max_level} < required {effective_level}"
                )
                if best_insufficient is None or cand_rank > LEVEL_RANK[best_insufficient.max_level]:
                    best_insufficient = cand

        def _sort_key(c: _EvaluatedCandidate) -> tuple[float, int, int, str]:
            overshoot = LEVEL_RANK[c.max_level] - required_rank
            return (c.cost_weight, overshoot, 1 if c.is_inherit else 0, c.selector)

        if sufficient_in_budget:
            winner = min(sufficient_in_budget, key=_sort_key)
            reason = (
                f"Selected {winner.selector} ({winner.model_class}:{winner.effort}, "
                f"max={winner.max_level}, cost={winner.cost_weight:g} <= ceiling={ceiling:g}) "
                f"for {effective_level}."
            )
            grant = self.issue_grant(
                task_id=resolved_task_id,
                required_level=effective_level,
                resolved_class=winner.model_class,
                resolved_effort=winner.effort,
                selector=winner.selector,
                session=session,
                allow_overcost=False,
                reason=reason,
                ttl_sec=grant_ttl_sec,
                now=now,
                secret=secret,
            )
            return CapabilityDecision(
                allowed=True,
                exit_code=EXIT_OK,
                code=CODE_OK,
                status=STATUS_READY,
                task_id=resolved_task_id,
                required_level=base_level,
                effective_level=effective_level,
                selector=winner.selector,
                resolved_class=winner.model_class,
                resolved_effort=winner.effort,
                cost_weight=winner.cost_weight,
                cost_ceiling=ceiling,
                allow_overcost=False,
                used_inherit=winner.is_inherit,
                grant=grant,
                reason=reason,
                rejected_candidates=tuple(rejected),
            )

        if sufficient_over_budget:
            cheapest_over = min(sufficient_over_budget, key=_sort_key)
            if allow_overcost:
                reason = (
                    f"Overcost override enabled: selected {cheapest_over.selector} "
                    f"({cheapest_over.model_class}:{cheapest_over.effort}, "
                    f"cost={cheapest_over.cost_weight:g} > ceiling={ceiling:g}) "
                    f"for {effective_level}."
                )
                grant = self.issue_grant(
                    task_id=resolved_task_id,
                    required_level=effective_level,
                    resolved_class=cheapest_over.model_class,
                    resolved_effort=cheapest_over.effort,
                    selector=cheapest_over.selector,
                    session=session,
                    allow_overcost=True,
                    reason=reason,
                    ttl_sec=grant_ttl_sec,
                    now=now,
                    secret=secret,
                )
                return CapabilityDecision(
                    allowed=True,
                    exit_code=EXIT_OK,
                    code=CODE_OK,
                    status=STATUS_READY,
                    task_id=resolved_task_id,
                    required_level=base_level,
                    effective_level=effective_level,
                    selector=cheapest_over.selector,
                    resolved_class=cheapest_over.model_class,
                    resolved_effort=cheapest_over.effort,
                    cost_weight=cheapest_over.cost_weight,
                    cost_ceiling=ceiling,
                    allow_overcost=True,
                    used_inherit=cheapest_over.is_inherit,
                    grant=grant,
                    reason=reason,
                    rejected_candidates=tuple(rejected),
                )

            reason = (
                f"Cheapest sufficient dispatch {cheapest_over.selector} "
                f"({cheapest_over.model_class}:{cheapest_over.effort}, cost={cheapest_over.cost_weight:g}) "
                f"exceeds {effective_level} cost ceiling ({ceiling:g}). "
                "Provide a cheaper explicit selector or pass --allow-overcost."
            )
            return CapabilityDecision(
                allowed=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_COST_CEILING_EXCEEDED,
                status=STATUS_BLOCKED_BY_CAPABILITY,
                task_id=resolved_task_id,
                required_level=base_level,
                effective_level=effective_level,
                selector=cheapest_over.selector,
                resolved_class=cheapest_over.model_class,
                resolved_effort=cheapest_over.effort,
                cost_weight=cheapest_over.cost_weight,
                cost_ceiling=ceiling,
                allow_overcost=False,
                used_inherit=cheapest_over.is_inherit,
                grant=None,
                reason=reason,
                rejected_candidates=tuple(rejected),
            )

        if saw_unverified_inherit and not candidates:
            reason = (
                f"Cannot dispatch {resolved_task_id} ({effective_level}) via unverified inherit: "
                "parent session model and effort must be explicitly known."
            )
            return CapabilityDecision(
                allowed=False,
                exit_code=EXIT_BLOCKED,
                code=CODE_INHERIT_UNVERIFIED,
                status=STATUS_BLOCKED_BY_CAPABILITY,
                task_id=resolved_task_id,
                required_level=base_level,
                effective_level=effective_level,
                cost_ceiling=ceiling,
                reason=reason,
                rejected_candidates=tuple(rejected),
            )

        max_desc = (
            f"{best_insufficient.model_class}:{best_insufficient.effort} ({best_insufficient.max_level})"
            if best_insufficient is not None
            else "none"
        )
        reason = (
            f"Session cannot reach required capability {effective_level} "
            f"(max reachable: {max_desc}). Switch to a stronger session or selector."
        )
        return CapabilityDecision(
            allowed=False,
            exit_code=EXIT_BLOCKED,
            code=CODE_CAPABILITY_INSUFFICIENT,
            status=STATUS_BLOCKED_BY_CAPABILITY,
            task_id=resolved_task_id,
            required_level=base_level,
            effective_level=effective_level,
            cost_ceiling=ceiling,
            reason=reason,
            rejected_candidates=tuple(rejected),
        )

    # -- 3-Stage Cognitive Escalation Generator -----------------------------

    def build_escalation_plan(
        self,
        attempt: int,
        base_level: str,
        *,
        error_sigs: Sequence[str] = (),
        stderr_tail: str = "",
        diff_summary: str = "",
        single_model_runtime: bool = False,
    ) -> EscalationPlan:
        """
        Generate the 3-stage cognitive escalation plan:
          Stage 1 (attempt 1): Direct
          Stage 2 (attempt 2): Diagnostic + Diff/Stderr
          Stage 3 (attempt 3+): Surgical Containment

        Effective on both multi-tier and single-model runtimes.
        """
        norm_attempt = max(1, int(attempt))
        stage_num = min(3, norm_attempt)
        spec = self.config.escalation_stages[stage_num]
        norm_base = normalize_capability_level(
            base_level, legacy_aliases=self.config.legacy_aliases
        )
        eff_rank = min(5, LEVEL_RANK[norm_base] + spec.level_bump)
        eff_level = RANK_TO_LEVEL[eff_rank]

        lines: list[str] = [
            f"## Escalation Stage {spec.stage}/3: {spec.label} (Attempt {norm_attempt})",
            f"- Base capability: `{norm_base}` | Effective target: `{eff_level}`",
        ]
        if single_model_runtime:
            lines.append(
                "- Runtime mode: single-model (escalating cognitive discipline without model swap)"
            )
        lines.append("### Directives")
        for directive in spec.directives:
            lines.append(f"- {directive}")

        if stage_num >= 2:
            if error_sigs:
                lines.append(f"### Prior Error Signatures\n- {', '.join(str(s) for s in error_sigs)}")
            if diff_summary.strip():
                lines.append(f"### Prior Diff Summary\n```diff\n{diff_summary.strip()}\n```")
            if stderr_tail.strip():
                lines.append(f"### Prior Stderr Tail\n```\n{stderr_tail.strip()}\n```")

        return EscalationPlan(
            attempt=norm_attempt,
            stage=spec.stage,
            mode=spec.mode,
            label=spec.label,
            base_level=norm_base,
            effective_level=eff_level,
            directives=spec.directives,
            prompt_block="\n".join(lines),
        )


__all__ = [
    "CAPABILITY_LEVELS",
    "CODE_CAPABILITY_INSUFFICIENT",
    "CODE_COST_CEILING_EXCEEDED",
    "CODE_GRANT_EXPIRED",
    "CODE_GRANT_INVALID_SIGNATURE",
    "CODE_GRANT_LEVEL_MISMATCH",
    "CODE_GRANT_TASK_MISMATCH",
    "CODE_INHERIT_UNVERIFIED",
    "CODE_OK",
    "CODE_SESSION_DRIFT_DETECTED",
    "CapabilityConfig",
    "CapabilityConfigError",
    "CapabilityDecision",
    "CapabilityGateError",
    "CapabilityRouter",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_GRANT_TTL_SEC",
    "DEFAULT_LEGACY_ALIASES",
    "DEFAULT_LOCAL_PATH",
    "DEFAULT_RUNTIME_SELECTORS",
    "EFFORT_LEVELS",
    "EXIT_BLOCKED",
    "EXIT_OK",
    "EscalationPlan",
    "EscalationStageSpec",
    "GrantVerificationResult",
    "LEVEL_RANK",
    "LevelSpec",
    "MAX_GRANT_TTL_SEC",
    "MODEL_CLASSES",
    "MatrixCell",
    "RANK_TO_LEVEL",
    "STATUS_BLOCKED_BY_CAPABILITY",
    "STATUS_READY",
    "SelectorRecommendation",
    "SelectorSpec",
    "SessionEnvelope",
    "build_session_envelope",
    "default_selector_for_level",
    "default_selectors_for_runtime",
    "discover_transcript_path",
    "escalated_level",
    "introspect_transcript_model",
    "load_capability_config",
    "normalize_capability_level",
    "normalize_effort",
    "normalize_model_class",
    "parse_session_spec",
]
