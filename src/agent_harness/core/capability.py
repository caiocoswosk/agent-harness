"""
100% Vendor-Agnostic 2D (Model Class x Reasoning Effort) Capability Router,
Runtime Capability Handshake, Budget Profiles, Pluggable Session Introspection,
Mid-Session Drift Gate, 3-Stage Cognitive Escalation, and Empirical Model Telemetry.

Pure Python 3.10+ stdlib, O(1) evaluation (< 1 ms), zero hardcoded vendor tables or SKUs.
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
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, NamedTuple, Protocol, Sequence, runtime_checkable

from .ports import (
    DispatchGrant,
    HarnessError,
    RuntimeMenu,
    RuntimeMenuSelector,
    TaskSpec,
)

# ---------------------------------------------------------------------------
# Constants & Canonical Vocabularies (100% Timeless & Vendor-Agnostic)
# ---------------------------------------------------------------------------

MODEL_CLASSES: tuple[str, ...] = ("economy", "standard", "frontier")
EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high")
CAPABILITY_LEVELS: tuple[str, ...] = ("L1", "L2", "L3", "L4", "L5")
BUDGET_PROFILES: tuple[str, ...] = ("budget", "balanced", "quality")
DEFAULT_BUDGET_PROFILE = "balanced"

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
RUNTIME_MENU_SCHEMA_VERSION = 1
MODEL_INSIGHTS_SCHEMA_VERSION = 1

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_RUNTIME_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_UNKNOWN_TOKENS = frozenset({"", "unknown", "none", "null", "unset", "auto"})


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CapabilityConfigError(HarnessError):
    """Raised when capability configuration, runtime menu, or overrides are malformed."""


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


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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


def normalize_budget_profile(value: str | None) -> str:
    """Normalize budget profile to 'budget' | 'balanced' | 'quality'."""
    if value is None:
        return DEFAULT_BUDGET_PROFILE
    cleaned = str(value).strip().lower()
    if not cleaned or cleaned in _UNKNOWN_TOKENS:
        return DEFAULT_BUDGET_PROFILE
    if cleaned in BUDGET_PROFILES:
        return cleaned
    raise ValueError(f"Unsupported budget profile: {value!r}")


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
    """Resolve a file or session artifact directory to an existing transcript.jsonl file."""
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
    Resolve an active conversation `transcript.jsonl` when explicit path, session dir,
    or conversation environment metadata is provided.

    Uses generic HARNESS_* env variables (and runtime-scoped ANTIGRAVITY_* vars when
    running under that runtime) without hardcoding commercial vendor directory names.
    Never blindly scans unrelated sessions on disk.
    """
    env_map = os.environ if env is None else env
    rt_norm = str(runtime or "").strip().lower()
    allow_agy_env = rt_norm in ("", "antigravity", "agy", "generic")

    # 1. Explicit transcript_path argument or HARNESS_TRANSCRIPT_PATH
    direct = transcript_path if transcript_path is not None else env_map.get("HARNESS_TRANSCRIPT_PATH")
    if direct is not None and str(direct).strip():
        return _resolve_transcript_candidate(pathlib.Path(str(direct).strip()))

    # Resolve conversation identifier when supplied
    raw_conv_id = conversation_id or env_map.get("HARNESS_CONVERSATION_ID")
    if not raw_conv_id and allow_agy_env:
        raw_conv_id = env_map.get("ANTIGRAVITY_CONVERSATION_ID")
    conv_id = str(raw_conv_id).strip() if raw_conv_id else ""
    if conv_id and not _is_safe_conversation_id(conv_id):
        conv_id = ""

    # 2. Explicit session / brain / artifact directory
    raw_brain = brain_dir
    if raw_brain is None:
        raw_brain = env_map.get("HARNESS_BRAIN_DIR") or env_map.get("HARNESS_ARTIFACT_DIR")
    if raw_brain is None and allow_agy_env:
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

    # 3. Conversation ID under <app_data_dir>/brain/<id> or <app_data_dir>/sessions/<id>
    if conv_id:
        candidate_dirs: list[pathlib.Path] = []
        raw_app_data = app_data_dir
        if raw_app_data is None:
            raw_app_data = env_map.get("HARNESS_APP_DATA_DIR")
        if raw_app_data is None and allow_agy_env:
            raw_app_data = env_map.get("ANTIGRAVITY_APP_DATA_DIR") or env_map.get("ANTIGRAVITY_DATA_DIR")

        if raw_app_data is not None and str(raw_app_data).strip():
            base = pathlib.Path(str(raw_app_data).strip()).expanduser()
            candidate_dirs.append(base / "brain" / conv_id)
            candidate_dirs.append(base / "sessions" / conv_id)
            candidate_dirs.append(base / conv_id)
        else:
            home_env = env_map.get("HOME")
            home_dir = pathlib.Path(home_env).expanduser() if home_env else pathlib.Path.home()
            xdg_data = env_map.get("XDG_DATA_HOME")
            data_base = pathlib.Path(xdg_data).expanduser() if xdg_data else (home_dir / ".local" / "share")
            candidate_dirs.append(data_base / "agent-harness" / "sessions" / conv_id)
            candidate_dirs.append(home_dir / ".agent-harness" / "sessions" / conv_id)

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
class BudgetProfileSpec:
    """Vendor-agnostic budget policy ('budget' | 'balanced' | 'quality')."""

    name: str
    description: str
    cost_ceilings: Mapping[str, float]
    forbid_classes: frozenset[str] = frozenset()
    preferred_pairs: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    prefer_order: bool = False

    def __post_init__(self) -> None:
        norm_name = normalize_budget_profile(self.name)
        object.__setattr__(self, "name", norm_name)
        object.__setattr__(self, "forbid_classes", frozenset(self.forbid_classes))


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
    """Abstract (selector, effort) recommendation for a runtime and capability level."""

    selector: str
    effort: str


# Universal vendor-agnostic fallback: zero hardcoded commercial runtime tables.
DEFAULT_RUNTIME_SELECTORS: Mapping[str, tuple[SelectorSpec, ...]] = MappingProxyType(
    {
        "generic": (
            SelectorSpec(name="inherit", is_inherit=True, can_override_effort=False),
        ),
    }
)


def _default_budget_profiles(levels: Mapping[str, LevelSpec]) -> dict[str, BudgetProfileSpec]:
    """Built-in fallback budget profile specs if omitted from a custom capabilities.json."""
    balanced_ceilings = MappingProxyType({lvl: levels[lvl].cost_ceiling for lvl in CAPABILITY_LEVELS})
    return {
        "budget": BudgetProfileSpec(
            name="budget",
            description="Cost-conscious policy: tighter cost ceilings; blocks frontier unless allow_overcost is enabled.",
            cost_ceilings=MappingProxyType(
                {"L1": 2.0, "L2": 3.0, "L3": 5.0, "L4": 8.0, "L5": 8.0}
            ),
            forbid_classes=frozenset({"frontier"}),
            preferred_pairs=MappingProxyType({}),
            prefer_order=False,
        ),
        "balanced": BudgetProfileSpec(
            name="balanced",
            description="Default 2D policy: L1-L2 -> economy, L3-L4 -> standard, L5 -> frontier.",
            cost_ceilings=balanced_ceilings,
            forbid_classes=frozenset(),
            preferred_pairs=MappingProxyType({}),
            prefer_order=False,
        ),
        "quality": BudgetProfileSpec(
            name="quality",
            description="Maximum quality policy: unlocks standard:high and frontier starting at L3/L4.",
            cost_ceilings=MappingProxyType(
                {"L1": 5.0, "L2": 8.0, "L3": 15.0, "L4": 25.0, "L5": 25.0}
            ),
            forbid_classes=frozenset(),
            preferred_pairs=MappingProxyType(
                {
                    "L3": ("standard:high", "frontier:medium", "frontier:low", "standard:medium"),
                    "L4": ("frontier:medium", "frontier:high", "standard:high"),
                    "L5": ("frontier:high", "standard:high"),
                }
            ),
            prefer_order=True,
        ),
    }


# ---------------------------------------------------------------------------
# Runtime Capability Handshake (`runtime-menu-<runtime>.json`)
# ---------------------------------------------------------------------------


def _runtime_slug(runtime: str | None) -> str:
    raw = str(runtime or "generic").strip().lower()
    slug = _RUNTIME_SLUG_RE.sub("-", raw).strip("-")
    return slug or "generic"


def runtime_menu_path(
    state_dir: str | pathlib.Path,
    runtime: str | None = None,
) -> pathlib.Path:
    """Return the ephemeral session menu cache path under `<state_dir>`."""
    base = pathlib.Path(state_dir)
    if runtime is not None and str(runtime).strip():
        return base / f"runtime-menu-{_runtime_slug(runtime)}.json"
    return base / "runtime-menu.json"


def _normalize_runtime_menu(
    runtime: str,
    menu_data: RuntimeMenu | Mapping[str, Any],
    *,
    now: dt.datetime | None = None,
) -> RuntimeMenu:
    rt_norm = str(runtime or "").strip().lower()
    if isinstance(menu_data, RuntimeMenu):
        raw: dict[str, Any] = menu_data.to_dict()
    elif isinstance(menu_data, Mapping):
        raw = dict(menu_data)
    else:
        raise CapabilityConfigError(
            f"menu_data must be a RuntimeMenu or mapping, got {type(menu_data).__name__}"
        )

    eff_runtime = rt_norm or str(raw.get("runtime", "")).strip().lower() or "generic"
    registered_at = str(raw.get("registered_at") or "").strip() or _format_iso(_utc_now(now))

    raw_session_model = str(raw.get("session_model") or "").strip()
    if raw_session_model.lower() in _UNKNOWN_TOKENS:
        raw_session_model = ""

    raw_session_class = raw.get("session_class")
    session_class = ""
    if raw_session_class is not None and str(raw_session_class).strip():
        try:
            norm_cls = normalize_model_class(str(raw_session_class))
        except ValueError as exc:
            raise CapabilityConfigError(str(exc)) from exc
        session_class = norm_cls or ""

    raw_session_effort = raw.get("session_effort")
    session_effort = ""
    if raw_session_effort is not None and str(raw_session_effort).strip():
        try:
            norm_eff = normalize_effort(str(raw_session_effort))
        except ValueError as exc:
            raise CapabilityConfigError(str(exc)) from exc
        session_effort = norm_eff or ""

    can_override_effort = bool(raw.get("can_override_effort", False))
    raw_selectors = raw.get("selectors")
    if raw_selectors is None:
        raw_selectors = ()
    if not isinstance(raw_selectors, (list, tuple)):
        raise CapabilityConfigError("RuntimeMenu 'selectors' must be a list or tuple")

    normalized_selectors: list[RuntimeMenuSelector] = []
    seen: set[str] = set()
    for item in raw_selectors:
        if isinstance(item, RuntimeMenuSelector):
            sel_dict = item.to_dict()
        elif isinstance(item, Mapping):
            sel_dict = dict(item)
        else:
            raise CapabilityConfigError(
                f"Invalid selector entry in RuntimeMenu: {item!r}"
            )

        name = str(sel_dict.get("name") or "").strip()
        if not name:
            raise CapabilityConfigError("RuntimeMenu selector missing non-empty 'name'")
        if name in seen:
            continue
        seen.add(name)

        is_inherit = bool(sel_dict.get("is_inherit", False) or name.lower() == "inherit")
        raw_cls = sel_dict.get("model_class")
        model_class = ""
        if not is_inherit and raw_cls is not None and str(raw_cls).strip():
            try:
                norm_c = normalize_model_class(str(raw_cls))
            except ValueError as exc:
                raise CapabilityConfigError(str(exc)) from exc
            model_class = norm_c or ""

        raw_fixed = sel_dict.get("fixed_effort")
        fixed_effort = ""
        if raw_fixed is not None and str(raw_fixed).strip():
            try:
                norm_f = normalize_effort(str(raw_fixed))
            except ValueError as exc:
                raise CapabilityConfigError(str(exc)) from exc
            fixed_effort = norm_f or ""

        sel_can_override = bool(
            sel_dict["can_override_effort"]
            if "can_override_effort" in sel_dict
            else (False if fixed_effort else can_override_effort)
        )

        normalized_selectors.append(
            RuntimeMenuSelector(
                name=name,
                model_class=model_class,
                fixed_effort=fixed_effort,
                can_override_effort=sel_can_override,
                is_inherit=is_inherit,
            )
        )

    schema_version = int(raw.get("schema_version", RUNTIME_MENU_SCHEMA_VERSION))
    return RuntimeMenu(
        runtime=eff_runtime,
        registered_at=registered_at,
        session_model=raw_session_model,
        session_class=session_class,
        session_effort=session_effort,
        can_override_effort=can_override_effort,
        selectors=tuple(normalized_selectors),
        schema_version=schema_version,
    )


def register_runtime_menu(
    state_dir: str | pathlib.Path,
    runtime: str,
    menu_data: RuntimeMenu | Mapping[str, Any],
    *,
    now: dt.datetime | None = None,
) -> RuntimeMenu:
    """
    Validate and persist an ephemeral Runtime Capability Handshake menu under
    `<state_dir>/runtime-menu-<runtime>.json`.
    """
    menu = _normalize_runtime_menu(runtime, menu_data, now=now)
    target = runtime_menu_path(state_dir, menu.runtime)
    _atomic_write_json(target, menu.to_dict())
    return menu


def load_runtime_menu(
    state_dir: str | pathlib.Path | None,
    runtime: str | None = None,
) -> RuntimeMenu | None:
    """
    Load a persisted `RuntimeMenu` from `<state_dir>/runtime-menu-<runtime>.json`,
    falling back to `<state_dir>/runtime-menu.json` if present and matching.
    Returns None when no menu has been registered yet.
    """
    if state_dir is None:
        return None
    base = pathlib.Path(state_dir)
    if not base.exists():
        return None

    candidates: list[pathlib.Path] = []
    rt_slug = _runtime_slug(runtime) if runtime is not None and str(runtime).strip() else None
    if rt_slug is not None:
        candidates.append(base / f"runtime-menu-{rt_slug}.json")
    candidates.append(base / "runtime-menu.json")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CapabilityConfigError(f"Malformed runtime menu cache {path}: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise CapabilityConfigError(f"Runtime menu cache must be a JSON object: {path}")
        menu = _normalize_runtime_menu(str(raw.get("runtime") or runtime or "generic"), raw)
        if rt_slug is not None and path.name == "runtime-menu.json":
            menu_slug = _runtime_slug(menu.runtime)
            if menu_slug not in (rt_slug, "generic"):
                continue
        return menu

    return None


def runtime_menu_to_selectors(menu: RuntimeMenu) -> tuple[SelectorSpec, ...]:
    """Convert a registered `RuntimeMenu` into concrete `SelectorSpec` entries."""
    if not menu.selectors:
        return (
            SelectorSpec(
                name="inherit",
                is_inherit=True,
                can_override_effort=menu.can_override_effort,
            ),
        )
    specs: list[SelectorSpec] = []
    for item in menu.selectors:
        specs.append(
            SelectorSpec(
                name=item.name,
                model_class=item.model_class or None,
                can_override_effort=bool(item.can_override_effort),
                fixed_effort=item.fixed_effort or None,
                is_inherit=bool(item.is_inherit or item.name.lower() == "inherit"),
            )
        )
    return tuple(specs)


def default_selectors_for_runtime(
    runtime: str | None = None,
    *,
    state_dir: str | pathlib.Path | None = None,
    runtime_menu: RuntimeMenu | None = None,
) -> tuple[SelectorSpec, ...]:
    """
    Return the active `SelectorSpec` tuple for a runtime.

    Checks an explicit `runtime_menu` or persisted `<state_dir>/runtime-menu-<runtime>.json`
    first; otherwise returns the universal `inherit`-only fallback (zero vendor tables).
    """
    menu = runtime_menu if runtime_menu is not None else load_runtime_menu(state_dir, runtime)
    if menu is not None:
        return runtime_menu_to_selectors(menu)
    return DEFAULT_RUNTIME_SELECTORS["generic"]


# ---------------------------------------------------------------------------
# Extensible SessionIntrospector Registry (Zero Vendor SKU Tables)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionIntrospectionResult:
    """Normalized live session metadata returned by a `SessionIntrospector`."""

    parent_model: str | None = None
    parent_effort: str | None = None
    parent_class: str | None = None
    can_override_effort: bool | None = None
    selectors: tuple[SelectorSpec, ...] = ()
    source: str = "introspector"
    declared_model: str | None = None
    override_declared: bool = False


@runtime_checkable
class SessionIntrospector(Protocol):
    """Pluggable contract for inspecting live session metadata from env, transcript, or CLI."""

    name: str

    def introspect(
        self,
        *,
        runtime: str = "generic",
        env: Mapping[str, str] | None = None,
        transcript_path: str | pathlib.Path | None = None,
        conversation_id: str | None = None,
        app_data_dir: str | pathlib.Path | None = None,
        brain_dir: str | pathlib.Path | None = None,
        prefer_transcript: bool = True,
    ) -> SessionIntrospectionResult | None:
        ...


class EnvSessionIntrospector:
    """Default introspector reading generic HARNESS_SESSION* environment variables."""

    name = "env"

    def introspect(
        self,
        *,
        runtime: str = "generic",
        env: Mapping[str, str] | None = None,
        transcript_path: str | pathlib.Path | None = None,
        conversation_id: str | None = None,
        app_data_dir: str | pathlib.Path | None = None,
        brain_dir: str | pathlib.Path | None = None,
        prefer_transcript: bool = True,
    ) -> SessionIntrospectionResult | None:
        env_map = os.environ if env is None else env
        spec_raw = env_map.get("HARNESS_SESSION")
        env_effort = env_map.get("HARNESS_SESSION_EFFORT")
        spec_model, spec_effort = parse_session_spec(spec_raw, default_effort=env_effort)
        model = spec_model or env_map.get("HARNESS_SESSION_MODEL")
        if model is not None:
            model = str(model).strip()
            if model.lower() in _UNKNOWN_TOKENS:
                model = None
        if model is None and spec_effort is None:
            return None
        return SessionIntrospectionResult(
            parent_model=model,
            parent_effort=spec_effort,
            source="env",
            declared_model=model,
            override_declared=False,
        )


class TranscriptSessionIntrospector:
    """Default introspector discovering and reading live JSONL transcript metadata."""

    name = "transcript"

    def introspect(
        self,
        *,
        runtime: str = "generic",
        env: Mapping[str, str] | None = None,
        transcript_path: str | pathlib.Path | None = None,
        conversation_id: str | None = None,
        app_data_dir: str | pathlib.Path | None = None,
        brain_dir: str | pathlib.Path | None = None,
        prefer_transcript: bool = True,
    ) -> SessionIntrospectionResult | None:
        env_map = os.environ if env is None else env
        t_path = discover_transcript_path(
            transcript_path,
            conversation_id=conversation_id,
            app_data_dir=app_data_dir,
            brain_dir=brain_dir,
            runtime=runtime,
            env=env_map,
        )
        if t_path is None:
            return None
        t_model, t_effort = introspect_transcript_model(t_path)
        if t_model is None and t_effort is None:
            return None
        return SessionIntrospectionResult(
            parent_model=t_model,
            parent_effort=t_effort,
            source="transcript",
            override_declared=bool(prefer_transcript),
        )


@dataclass(frozen=True)
class _RegisteredIntrospector:
    name: str
    priority: int
    introspector: SessionIntrospector


_INTROSPECTOR_REGISTRY: list[_RegisteredIntrospector] = []


def reset_introspectors() -> None:
    """Restore the `SessionIntrospector` registry to its default vendor-agnostic introspectors."""
    _INTROSPECTOR_REGISTRY.clear()
    _INTROSPECTOR_REGISTRY.append(_RegisteredIntrospector("env", 10, EnvSessionIntrospector()))
    _INTROSPECTOR_REGISTRY.append(
        _RegisteredIntrospector("transcript", 20, TranscriptSessionIntrospector())
    )


def register_introspector(
    introspector: SessionIntrospector,
    *,
    name: str | None = None,
    priority: int = 100,
) -> None:
    """Register (or replace by name) a pluggable `SessionIntrospector`."""
    resolved_name = str(name or getattr(introspector, "name", "")).strip()
    if not resolved_name:
        raise ValueError("Introspector must have a non-empty name")
    if not callable(getattr(introspector, "introspect", None)):
        raise TypeError("Introspector must implement an introspect(...) method")

    _INTROSPECTOR_REGISTRY[:] = [
        entry for entry in _INTROSPECTOR_REGISTRY if entry.name != resolved_name
    ]
    _INTROSPECTOR_REGISTRY.append(
        _RegisteredIntrospector(resolved_name, int(priority), introspector)
    )
    _INTROSPECTOR_REGISTRY.sort(key=lambda e: (e.priority, e.name))


def unregister_introspector(name: str) -> bool:
    """Remove a registered `SessionIntrospector` by name. Returns True if removed."""
    before = len(_INTROSPECTOR_REGISTRY)
    _INTROSPECTOR_REGISTRY[:] = [e for e in _INTROSPECTOR_REGISTRY if e.name != name]
    return len(_INTROSPECTOR_REGISTRY) < before


def list_introspectors() -> tuple[str, ...]:
    """Return registered introspector names in execution priority order."""
    return tuple(e.name for e in _INTROSPECTOR_REGISTRY)


def introspect_session(
    *,
    runtime: str = "generic",
    env: Mapping[str, str] | None = None,
    transcript_path: str | pathlib.Path | None = None,
    conversation_id: str | None = None,
    app_data_dir: str | pathlib.Path | None = None,
    brain_dir: str | pathlib.Path | None = None,
    prefer_transcript: bool = True,
) -> SessionIntrospectionResult:
    """Run all registered `SessionIntrospector` plugins and merge their observations."""
    env_map = os.environ if env is None else env
    resolved_model: str | None = None
    resolved_effort: str | None = None
    resolved_class: str | None = None
    resolved_can_override: bool | None = None
    resolved_selectors: tuple[SelectorSpec, ...] = ()
    resolved_source = "env"
    declared_model: str | None = None
    override_declared = False

    for entry in list(_INTROSPECTOR_REGISTRY):
        result = entry.introspector.introspect(
            runtime=runtime,
            env=env_map,
            transcript_path=transcript_path,
            conversation_id=conversation_id,
            app_data_dir=app_data_dir,
            brain_dir=brain_dir,
            prefer_transcript=prefer_transcript,
        )
        if result is None:
            continue

        if result.declared_model is not None and declared_model is None:
            declared_model = result.declared_model

        if result.parent_model is not None:
            if resolved_model is None or result.override_declared:
                resolved_model = result.parent_model
                resolved_source = result.source or entry.name
                if result.override_declared:
                    override_declared = True

        if result.parent_effort is not None:
            if resolved_effort is None or result.override_declared:
                resolved_effort = result.parent_effort

        if result.parent_class is not None:
            if resolved_class is None or result.override_declared:
                resolved_class = result.parent_class

        if result.can_override_effort is not None:
            resolved_can_override = bool(result.can_override_effort)

        if result.selectors:
            resolved_selectors = tuple(result.selectors)

    return SessionIntrospectionResult(
        parent_model=resolved_model,
        parent_effort=resolved_effort,
        parent_class=resolved_class,
        can_override_effort=resolved_can_override,
        selectors=resolved_selectors,
        source=resolved_source,
        declared_model=declared_model,
        override_declared=override_declared,
    )


# Initialize default vendor-agnostic introspectors at import time.
reset_introspectors()


# ---------------------------------------------------------------------------
# Session Envelope, Decisions & Escalation Contracts
# ---------------------------------------------------------------------------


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
    handshake_recommended: bool = False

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

        object.__setattr__(self, "handshake_recommended", bool(self.handshake_recommended))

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
    """Result of evaluating capability, budget profile, and cost gates for a task dispatch."""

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
    budget_profile: str = DEFAULT_BUDGET_PROFILE
    handshake_recommended: bool = False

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
            "budget_profile": self.budget_profile,
            "handshake_recommended": self.handshake_recommended,
        }


# Backwards-compatible & public alias for CapabilityDecision
DispatchDecision = CapabilityDecision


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
    budget_profiles: Mapping[str, BudgetProfileSpec] = field(
        default_factory=lambda: MappingProxyType({})
    )
    budget_profile: str = DEFAULT_BUDGET_PROFILE
    local_cost_ceilings: Mapping[str, float] = field(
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
    budget_profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CapabilityConfig:
    """Load `capabilities.json` merged with optional `.harness/local.json` and env overrides."""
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

    # Parse budget profiles
    budget_profiles_dict = _default_budget_profiles(levels_dict)
    raw_profiles = raw.get("budget_profiles")
    if isinstance(raw_profiles, Mapping):
        for p_name, p_raw in raw_profiles.items():
            if not isinstance(p_raw, Mapping):
                continue
            try:
                norm_p = normalize_budget_profile(str(p_name))
            except ValueError as exc:
                raise CapabilityConfigError(str(exc)) from exc
            base_prof = budget_profiles_dict[norm_p]
            ceilings = dict(base_prof.cost_ceilings)
            for lvl_k, ceil_v in (p_raw.get("cost_ceilings") or {}).items():
                lvl_n = normalize_capability_level(str(lvl_k), legacy_aliases=legacy_aliases)
                ceilings[lvl_n] = float(ceil_v)
            forbid_set: set[str] = set()
            for fc in p_raw.get("forbid_classes") or ():
                norm_fc = normalize_model_class(str(fc))
                if norm_fc is not None:
                    forbid_set.add(norm_fc)
            pref_map: dict[str, tuple[str, ...]] = {}
            for lvl_k, pairs_v in (p_raw.get("preferred_pairs") or {}).items():
                lvl_n = normalize_capability_level(str(lvl_k), legacy_aliases=legacy_aliases)
                pref_map[lvl_n] = tuple(str(x).strip().lower() for x in (pairs_v or ()) if str(x).strip())
            budget_profiles_dict[norm_p] = BudgetProfileSpec(
                name=norm_p,
                description=str(p_raw.get("description", base_prof.description)),
                cost_ceilings=MappingProxyType(ceilings),
                forbid_classes=frozenset(forbid_set),
                preferred_pairs=MappingProxyType(pref_map),
                prefer_order=bool(p_raw.get("prefer_order", base_prof.prefer_order)),
            )

    # Parse generic fallback classifier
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
    local_cost_ceilings: dict[str, float] = {}
    top_tier_class = "frontier"
    active_budget_profile = DEFAULT_BUDGET_PROFILE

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

        if section.get("budget_profile"):
            try:
                active_budget_profile = normalize_budget_profile(str(section["budget_profile"]))
            except ValueError as exc:
                raise CapabilityConfigError(str(exc)) from exc

        for lvl_key, ceil_val in (section.get("cost_ceilings") or {}).items():
            lvl_norm = normalize_capability_level(str(lvl_key), legacy_aliases=legacy_aliases)
            local_cost_ceilings[lvl_norm] = float(ceil_val)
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

    # Merge env overrides (higher precedence than local.json)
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

    if env_map.get("HARNESS_BUDGET_PROFILE"):
        try:
            active_budget_profile = normalize_budget_profile(env_map["HARNESS_BUDGET_PROFILE"])
        except ValueError as exc:
            raise CapabilityConfigError(str(exc)) from exc

    if budget_profile is not None:
        try:
            active_budget_profile = normalize_budget_profile(budget_profile)
        except ValueError as exc:
            raise CapabilityConfigError(str(exc)) from exc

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
        budget_profiles=MappingProxyType(budget_profiles_dict),
        budget_profile=active_budget_profile,
        local_cost_ceilings=MappingProxyType(local_cost_ceilings),
    )


# ---------------------------------------------------------------------------
# Session Envelope Builder (4-Layer Vendor-Agnostic Resolution)
# ---------------------------------------------------------------------------


def build_session_envelope(
    *,
    runtime: str = "generic",
    session_spec: str | None = None,
    parent_model: str | None = None,
    parent_effort: str | None = None,
    parent_class: str | None = None,
    selectors: Sequence[SelectorSpec] | None = None,
    can_override_effort: bool | None = None,
    top_tier_class: str | None = None,
    transcript_path: str | pathlib.Path | None = None,
    conversation_id: str | None = None,
    app_data_dir: str | pathlib.Path | None = None,
    brain_dir: str | pathlib.Path | None = None,
    prefer_transcript: bool = True,
    config: CapabilityConfig | None = None,
    state_dir: str | pathlib.Path | None = None,
    runtime_menu: RuntimeMenu | None = None,
    env: Mapping[str, str] | None = None,
) -> SessionEnvelope:
    """
    Build a normalized live SessionEnvelope using the 4-layer vendor-agnostic resolution order:
      1. Registered `RuntimeMenu` (explicit `runtime_menu` or `<state_dir>/runtime-menu-<runtime>.json`)
      2. Extensible `SessionIntrospector` registry (generic env vars & transcript discovery)
      3. Optional user `.harness/local.json` `selector_overrides` / `model_overrides`
      4. Universal `inherit`-only fallback (setting `handshake_recommended=True`)
    """
    env_map = os.environ if env is None else env
    cfg = config if config is not None else load_capability_config(env=env_map)

    rt_norm = str(runtime or "generic").strip().lower() or "generic"

    # Layer 1: Registered RuntimeMenu (handshake cache)
    menu = runtime_menu if runtime_menu is not None else load_runtime_menu(state_dir, rt_norm)

    # Layer 2: Pluggable SessionIntrospector registry
    introspected = introspect_session(
        runtime=rt_norm,
        env=env_map,
        transcript_path=transcript_path,
        conversation_id=conversation_id,
        app_data_dir=app_data_dir,
        brain_dir=brain_dir,
        prefer_transcript=prefer_transcript,
    )

    # Merge explicit CLI arguments with introspected env/transcript and runtime menu
    spec_model, spec_effort = parse_session_spec(session_spec)
    explicit_model = parent_model if parent_model is not None else spec_model
    explicit_effort = parent_effort if parent_effort is not None else spec_effort
    explicit_class = parent_class

    if explicit_model is not None:
        resolved_model: str | None = explicit_model
        declared_model: str | None = explicit_model
        source = "explicit"
    elif introspected.parent_model is not None:
        resolved_model = introspected.parent_model
        declared_model = introspected.declared_model or introspected.parent_model
        source = introspected.source
    elif menu is not None and menu.session_model:
        resolved_model = menu.session_model
        declared_model = menu.session_model
        source = "runtime_menu"
    else:
        resolved_model = None
        declared_model = None
        source = "env"

    if explicit_effort is not None:
        resolved_effort: str | None = explicit_effort
    elif introspected.parent_effort is not None:
        resolved_effort = introspected.parent_effort
    elif menu is not None and menu.session_effort:
        resolved_effort = menu.session_effort
    else:
        resolved_effort = None

    # Transcript / high-priority override_declared introspector wins over stale declared model
    if introspected.override_declared:
        if introspected.parent_model is not None and (prefer_transcript or not resolved_model):
            if declared_model is None:
                declared_model = resolved_model
            resolved_model = introspected.parent_model
            source = introspected.source
        if introspected.parent_effort is not None and (prefer_transcript or not resolved_effort):
            resolved_effort = introspected.parent_effort

    if explicit_class is not None:
        resolved_class: str | None = explicit_class
    elif introspected.parent_class is not None:
        resolved_class = introspected.parent_class
    elif menu is not None and menu.session_class and (
        not resolved_model or resolved_model == menu.session_model
    ):
        resolved_class = menu.session_class
    else:
        resolved_class = None

    # Layer 3: Local `.harness/local.json` selector_overrides
    rt_overrides = cfg.selector_overrides.get(rt_norm) or (
        cfg.selector_overrides.get("generic", {}) if rt_norm == "generic" else {}
    )

    # Resolve selector list across layers 1 -> 2 -> 3 -> 4
    using_caller_selectors = selectors is not None
    handshake_recommended = False
    if using_caller_selectors:
        base_selectors: Sequence[SelectorSpec] = selectors  # type: ignore[assignment]
        inferred_can_override = True
    elif menu is not None:
        base_selectors = runtime_menu_to_selectors(menu)
        inferred_can_override = bool(menu.can_override_effort)
    elif introspected.selectors:
        base_selectors = introspected.selectors
        inferred_can_override = (
            bool(introspected.can_override_effort)
            if introspected.can_override_effort is not None
            else any(s.can_override_effort for s in introspected.selectors)
        )
    else:
        # Layer 4: Universal inherit-only fallback (unless local overrides add selectors)
        base_selectors = DEFAULT_RUNTIME_SELECTORS["generic"]
        inferred_can_override = bool(rt_overrides)
        handshake_recommended = not bool(rt_overrides)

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

    if not using_caller_selectors:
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
        inferred_can_override if can_override_effort is None else bool(can_override_effort)
    )

    return SessionEnvelope(
        runtime=rt_norm,
        parent_model=resolved_model,
        parent_effort=resolved_effort,
        parent_class=resolved_class,
        can_override_effort=effective_can_override,
        selectors=tuple(resolved_selectors),
        top_tier_class=effective_top_tier,
        session_source=source,
        declared_model=declared_model,
        handshake_recommended=handshake_recommended,
    )


def _preferred_effort_for_level(
    level: str,
    cfg: CapabilityConfig,
    *,
    budget_profile: str | None = None,
) -> str:
    prof_name = normalize_budget_profile(budget_profile or cfg.budget_profile)
    prof = cfg.budget_profiles.get(prof_name)
    if prof is not None and level in prof.preferred_pairs:
        for pair in prof.preferred_pairs[level]:
            if ":" in pair:
                _, eff = pair.rsplit(":", 1)
                norm = normalize_effort(eff)
                if norm is not None:
                    return norm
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
    state_dir: str | pathlib.Path | None = None,
    runtime_menu: RuntimeMenu | None = None,
    budget_profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> SelectorRecommendation:
    """
    Return the optimal `(selector, effort)` recommendation for a runtime and capability level
    using the 4-layer resolution order (registered RuntimeMenu -> introspector -> local overrides
    -> universal `inherit`-only fallback).
    """
    env_map = os.environ if env is None else env
    cfg = config if config is not None else load_capability_config(env=env_map)
    eff_profile = normalize_budget_profile(budget_profile or cfg.budget_profile)

    base_level = normalize_capability_level(level, legacy_aliases=cfg.legacy_aliases)
    eff_level = escalated_level(base_level, attempt)
    preferred_effort = _preferred_effort_for_level(eff_level, cfg, budget_profile=eff_profile)

    empty_env: Mapping[str, str] = {}
    session = build_session_envelope(
        runtime=runtime,
        config=cfg,
        state_dir=state_dir,
        runtime_menu=runtime_menu,
        env=empty_env,
    )
    router = CapabilityRouter(cfg, secret=b"default-selector-eval", env=empty_env)
    decision = router.evaluate_dispatch(
        eff_level,
        session,
        task_id="DEFAULT",
        escalate_level=False,
        allow_overcost=False,
        budget_profile=eff_profile,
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
        budget_profile=eff_profile,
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
    O(1) (< 1 ms) 2D Capability x Effort Router, budget profile enforcer,
    strict `inherit` guard, mid-session drift gate, and 3-stage escalation generator.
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
        3. Generic structural size/tier fallback tokens (economy -> frontier -> standard)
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

        # 3. Generic structural size/tier fallback tokens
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

    def _resolve_budget_profile(self, budget_profile: str | None) -> BudgetProfileSpec:
        name = normalize_budget_profile(budget_profile or self.config.budget_profile)
        spec = self.config.budget_profiles.get(name)
        if spec is not None:
            return spec
        return _default_budget_profiles(self.config.levels)[name]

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
        budget_profile: str | None = None,
        grant_ttl_sec: int | None = None,
        now: dt.datetime | None = None,
        secret: bytes | str | None = None,
    ) -> CapabilityDecision:
        """
        Evaluate capability floor, budget profile, cost ceiling, and `inherit` guard in O(1) (< 1 ms).

        Returns a `CapabilityDecision` (alias `DispatchDecision`) with a signed `DispatchGrant`
        when allowed, or a deterministic blocked decision (`exit_code=2`,
        `status='blocked_by_capability'`) when capability is insufficient, `inherit` is unverified,
        or cost / budget profile ceiling is exceeded.
        """
        if isinstance(task_or_level, TaskSpec):
            resolved_task_id = task_id or task_or_level.id
            base_level = normalize_capability_level(
                task_or_level.capability, legacy_aliases=self.config.legacy_aliases
            )
            meta_ceiling = task_or_level.metadata.get("cost_ceiling")
            if cost_ceiling_override is None and meta_ceiling is not None:
                cost_ceiling_override = float(meta_ceiling)
            if budget_profile is None and task_or_level.metadata.get("budget_profile"):
                budget_profile = str(task_or_level.metadata["budget_profile"])
        else:
            resolved_task_id = task_id or "UNKNOWN"
            base_level = normalize_capability_level(
                str(task_or_level), legacy_aliases=self.config.legacy_aliases
            )

        effective_level = escalated_level(base_level, attempt) if escalate_level else base_level
        level_spec = self.config.levels[effective_level]
        required_rank = level_spec.rank

        profile_spec = self._resolve_budget_profile(budget_profile)
        if cost_ceiling_override is not None:
            ceiling = float(cost_ceiling_override)
        elif budget_profile is None and effective_level in self.config.local_cost_ceilings:
            ceiling = float(self.config.local_cost_ceilings[effective_level])
        else:
            ceiling = float(profile_spec.cost_ceilings.get(effective_level, level_spec.cost_ceiling))

        candidates, rejected, saw_unverified_inherit = self._enumerate_candidates(session)

        sufficient_in_budget: list[_EvaluatedCandidate] = []
        sufficient_over_budget: list[_EvaluatedCandidate] = []
        best_insufficient: _EvaluatedCandidate | None = None

        for cand in candidates:
            cand_rank = LEVEL_RANK[cand.max_level]
            if cand_rank >= required_rank:
                if cand.model_class in profile_spec.forbid_classes:
                    sufficient_over_budget.append(cand)
                    rejected.append(
                        f"{cand.selector}({cand.model_class}:{cand.effort}): "
                        f"class {cand.model_class!r} blocked by budget_profile={profile_spec.name!r}"
                    )
                elif cand.cost_weight <= ceiling:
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

        preferred_for_level = profile_spec.preferred_pairs.get(effective_level, ())
        pref_index = {pair: idx for idx, pair in enumerate(preferred_for_level)}

        def _sort_key(c: _EvaluatedCandidate) -> tuple[int, float, int, int, str]:
            pair_key = f"{c.model_class}:{c.effort}"
            pref_rank = pref_index.get(pair_key, len(pref_index)) if profile_spec.prefer_order else 0
            overshoot = LEVEL_RANK[c.max_level] - required_rank
            return (pref_rank, c.cost_weight, overshoot, 1 if c.is_inherit else 0, c.selector)

        if sufficient_in_budget:
            winner = min(sufficient_in_budget, key=_sort_key)
            reason = (
                f"Selected {winner.selector} ({winner.model_class}:{winner.effort}, "
                f"max={winner.max_level}, cost={winner.cost_weight:g} <= ceiling={ceiling:g}, "
                f"budget_profile={profile_spec.name}) for {effective_level}."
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
                budget_profile=profile_spec.name,
                handshake_recommended=session.handshake_recommended,
            )

        if sufficient_over_budget:
            cheapest_over = min(sufficient_over_budget, key=_sort_key)
            if allow_overcost:
                reason = (
                    f"Overcost override enabled: selected {cheapest_over.selector} "
                    f"({cheapest_over.model_class}:{cheapest_over.effort}, "
                    f"cost={cheapest_over.cost_weight:g}, ceiling={ceiling:g}, "
                    f"budget_profile={profile_spec.name}) for {effective_level}."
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
                    budget_profile=profile_spec.name,
                    handshake_recommended=session.handshake_recommended,
                )

            if cheapest_over.model_class in profile_spec.forbid_classes:
                reason = (
                    f"Dispatch {cheapest_over.selector} "
                    f"({cheapest_over.model_class}:{cheapest_over.effort}) is blocked by "
                    f"budget_profile={profile_spec.name!r} for {effective_level}. "
                    "Switch budget profile or pass --allow-overcost."
                )
            else:
                reason = (
                    f"Cheapest sufficient dispatch {cheapest_over.selector} "
                    f"({cheapest_over.model_class}:{cheapest_over.effort}, cost={cheapest_over.cost_weight:g}) "
                    f"exceeds {effective_level} cost ceiling ({ceiling:g}, budget_profile={profile_spec.name}). "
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
                budget_profile=profile_spec.name,
                handshake_recommended=session.handshake_recommended,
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
                budget_profile=profile_spec.name,
                handshake_recommended=session.handshake_recommended,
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
            budget_profile=profile_spec.name,
            handshake_recommended=session.handshake_recommended,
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


# ---------------------------------------------------------------------------
# Empirical Model Telemetry (Strictly Read-Only, Zero Config Mutation)
# ---------------------------------------------------------------------------

_CLAIM_EVENTS = frozenset({"task_claimed"})
_SUCCESS_EVENTS = frozenset({"verify_passed", "task_completed", "task_merged", "task_delivered"})
_FAILURE_EVENTS = frozenset({"verify_failed", "task_failed", "task_blocked", "timeout_exceeded"})
_ESCALATION_EVENTS = frozenset({"task_escalated"})


def _read_event_records(events_path: str | pathlib.Path | None) -> list[dict[str, Any]]:
    if events_path is None:
        return []
    path = pathlib.Path(events_path)
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, Mapping):
            records.append(dict(obj))
    return records


def _extract_event_type_and_payload(record: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    raw_type = record.get("event") or record.get("type") or record.get("event_type") or ""
    event_type = str(raw_type).strip().lower()
    payload = record.get("payload")
    if isinstance(payload, Mapping):
        merged = dict(record)
        merged.update(payload)
        return event_type, merged
    data = record.get("data")
    if isinstance(data, Mapping):
        merged = dict(record)
        merged.update(data)
        return event_type, merged
    return event_type, record


def _extract_selector_from_payload(payload: Mapping[str, Any]) -> str | None:
    for key in ("selector", "model", "resolved_model", "backend_model"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in _UNKNOWN_TOKENS:
            return val.strip()
    models = payload.get("models")
    if isinstance(models, Mapping):
        eco = str(payload.get("ecosystem") or payload.get("runtime") or "").strip()
        if eco and isinstance(models.get(eco), str) and models[eco].strip():
            return models[eco].strip()
        for key, val in models.items():
            if key != "agnostic" and isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_level_from_payload(payload: Mapping[str, Any]) -> str | None:
    for key in ("capability", "capability_level", "level", "effective_level", "required_level", "effort"):
        val = payload.get(key)
        if val is None or not str(val).strip():
            continue
        try:
            return normalize_capability_level(str(val))
        except ValueError:
            continue
    return None


def _extract_class_from_payload(payload: Mapping[str, Any]) -> str | None:
    for key in ("resolved_class", "model_class", "registered_class"):
        val = payload.get(key)
        if val is None or not str(val).strip():
            continue
        try:
            return normalize_model_class(str(val))
        except ValueError:
            continue
    return None


def analyze_model_insights(
    events_path: str | pathlib.Path | None,
    *,
    min_samples: int = 3,
    failure_threshold: float = 0.5,
    runtime_menu: RuntimeMenu | None = None,
) -> dict[str, Any]:
    """
    Analyze local `events.jsonl` to aggregate success/failure/escalation rates per
    `(model_or_selector, capability_level)` and surface read-only reclassification
    proposals when a selector underperforms or consistently requires escalation.

    Strictly read-only: NEVER mutates `capabilities.json`, `local.json`, or `runtime-menu*.json`.
    """
    min_n = max(1, int(min_samples))
    threshold = max(0.0, min(1.0, float(failure_threshold)))
    records = _read_event_records(events_path)

    menu_classes: dict[str, str] = {}
    if runtime_menu is not None:
        for sel in runtime_menu.selectors:
            if sel.model_class:
                menu_classes[sel.name] = sel.model_class

    # Track active attempt context per task_id so completion/failure/escalation events
    # inherit selector, model_class, and capability_level from TASK_CLAIMED when omitted.
    active_by_task: dict[str, dict[str, Any]] = {}
    active_by_task_attempt: dict[tuple[str, int], dict[str, Any]] = {}
    recorded_outcomes: set[tuple[str, int, str]] = set()
    # Track failed/escalated (selector, level) keys per task_id to attribute post-escalation recovery.
    escalated_origin_by_task: dict[str, list[tuple[str, str]]] = defaultdict(list)

    buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def _bucket(selector: str, level: str) -> dict[str, Any]:
        key = (selector, level)
        if key not in buckets:
            buckets[key] = {
                "model_or_selector": selector,
                "capability_level": level,
                "registered_class": menu_classes.get(selector),
                "successes": 0,
                "failures": 0,
                "escalations": 0,
                "succeeded_after_escalation": 0,
            }
        return buckets[key]

    for record in records:
        ev_type, payload = _extract_event_type_and_payload(record)
        task_id = str(payload.get("task_id") or "").strip()
        raw_attempt = payload.get("attempt")
        attempt = int(raw_attempt) if isinstance(raw_attempt, (int, float, str)) and str(raw_attempt).isdigit() else None

        sel = _extract_selector_from_payload(payload)
        lvl = _extract_level_from_payload(payload)
        m_cls = _extract_class_from_payload(payload)

        if ev_type in _CLAIM_EVENTS:
            if task_id:
                ctx = {
                    "selector": sel,
                    "level": lvl,
                    "model_class": m_cls,
                    "attempt": attempt or 1,
                }
                active_by_task[task_id] = ctx
                active_by_task_attempt[(task_id, attempt or 1)] = ctx
            continue

        # Backfill from prior TASK_CLAIMED context when omitted on outcome/escalation events
        ctx_hit: dict[str, Any] | None = None
        if task_id:
            if attempt is not None and (task_id, attempt) in active_by_task_attempt:
                ctx_hit = active_by_task_attempt[(task_id, attempt)]
            elif task_id in active_by_task:
                ctx_hit = active_by_task[task_id]
        if ctx_hit is not None:
            sel = sel or ctx_hit.get("selector")
            lvl = lvl or ctx_hit.get("level")
            m_cls = m_cls or ctx_hit.get("model_class")
            if attempt is None:
                attempt = ctx_hit.get("attempt")

        if ev_type in _ESCALATION_EVENTS:
            if sel and lvl:
                b = _bucket(sel, lvl)
                b["escalations"] += 1
                if m_cls and not b["registered_class"]:
                    b["registered_class"] = m_cls
                if task_id:
                    escalated_origin_by_task[task_id].append((sel, lvl))
            continue

        if ev_type in _SUCCESS_EVENTS:
            if sel and lvl:
                if task_id and attempt is not None:
                    dedup_key = (task_id, attempt, "success")
                    if dedup_key in recorded_outcomes:
                        continue
                    recorded_outcomes.add(dedup_key)
                b = _bucket(sel, lvl)
                b["successes"] += 1
                if m_cls and not b["registered_class"]:
                    b["registered_class"] = m_cls
            if task_id and task_id in escalated_origin_by_task:
                for orig_sel, orig_lvl in escalated_origin_by_task.pop(task_id):
                    _bucket(orig_sel, orig_lvl)["succeeded_after_escalation"] += 1
            continue

        if ev_type in _FAILURE_EVENTS:
            if sel and lvl:
                if task_id and attempt is not None:
                    dedup_key = (task_id, attempt, "failure")
                    if dedup_key in recorded_outcomes:
                        continue
                    recorded_outcomes.add(dedup_key)
                b = _bucket(sel, lvl)
                b["failures"] += 1
                if m_cls and not b["registered_class"]:
                    b["registered_class"] = m_cls

    stats: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []

    for (sel, lvl) in sorted(buckets.keys(), key=lambda pair: (pair[0], LEVEL_RANK.get(pair[1], 99))):
        b = buckets[(sel, lvl)]
        samples = b["successes"] + b["failures"]
        success_rate = round(b["successes"] / samples, 4) if samples > 0 else 0.0
        failure_rate = round(b["failures"] / samples, 4) if samples > 0 else 0.0
        stat_row = {
            "model_or_selector": sel,
            "capability_level": lvl,
            "registered_class": b["registered_class"],
            "samples": samples,
            "successes": b["successes"],
            "failures": b["failures"],
            "escalations": b["escalations"],
            "succeeded_after_escalation": b["succeeded_after_escalation"],
            "success_rate": success_rate,
            "failure_rate": failure_rate,
        }
        stats.append(stat_row)

        if samples < min_n:
            continue

        current_cls = b["registered_class"]
        if failure_rate >= threshold:
            if current_cls == "frontier":
                proposed_cls = "economy" if LEVEL_RANK[lvl] <= 3 else "standard"
            elif current_cls == "standard":
                proposed_cls = "economy"
            elif current_cls == "economy":
                proposed_cls = "economy"
            else:
                proposed_cls = "economy" if LEVEL_RANK[lvl] <= 3 else "standard"

            esc_note = ""
            if b["succeeded_after_escalation"] > 0:
                esc_note = (
                    f" ({b['succeeded_after_escalation']} task(s) only succeeded after escalation)"
                )
            elif b["escalations"] > 0:
                esc_note = f" ({b['escalations']} escalation(s) triggered)"

            recommendations.append(
                {
                    "kind": "reclassify_downgrade",
                    "selector": sel,
                    "capability_level": lvl,
                    "current_class": current_cls or "unclassified",
                    "proposed_class": proposed_cls,
                    "samples": samples,
                    "failures": b["failures"],
                    "escalations": b["escalations"],
                    "succeeded_after_escalation": b["succeeded_after_escalation"],
                    "failure_rate": failure_rate,
                    "mutated": False,
                    "reason": (
                        f"Selector '{sel}' failed {b['failures']}/{samples} ({failure_rate:.0%}) "
                        f"at {lvl}{esc_note}; consider reclassifying to '{proposed_cls}' "
                        f"or limiting it to lower capability levels."
                    ),
                }
            )
        elif (
            current_cls == "economy"
            and LEVEL_RANK[lvl] >= 3
            and success_rate >= 0.9
            and b["escalations"] == 0
        ):
            recommendations.append(
                {
                    "kind": "reclassify_upgrade",
                    "selector": sel,
                    "capability_level": lvl,
                    "current_class": current_cls,
                    "proposed_class": "standard",
                    "samples": samples,
                    "failures": b["failures"],
                    "escalations": b["escalations"],
                    "succeeded_after_escalation": b["succeeded_after_escalation"],
                    "failure_rate": failure_rate,
                    "mutated": False,
                    "reason": (
                        f"Selector '{sel}' succeeded {b['successes']}/{samples} ({success_rate:.0%}) "
                        f"at {lvl} with 0 escalations; consider promoting to 'standard'."
                    ),
                }
            )
        elif (
            current_cls == "standard"
            and LEVEL_RANK[lvl] == 5
            and success_rate >= 0.9
            and b["escalations"] == 0
        ):
            recommendations.append(
                {
                    "kind": "reclassify_upgrade",
                    "selector": sel,
                    "capability_level": lvl,
                    "current_class": current_cls,
                    "proposed_class": "frontier",
                    "samples": samples,
                    "failures": b["failures"],
                    "escalations": b["escalations"],
                    "succeeded_after_escalation": b["succeeded_after_escalation"],
                    "failure_rate": failure_rate,
                    "mutated": False,
                    "reason": (
                        f"Selector '{sel}' succeeded {b['successes']}/{samples} ({success_rate:.0%}) "
                        f"at L5 with 0 escalations; consider promoting to 'frontier'."
                    ),
                }
            )

    return {
        "schema_version": MODEL_INSIGHTS_SCHEMA_VERSION,
        "events_path": str(events_path) if events_path is not None else "",
        "events_scanned": len(records),
        "min_samples": min_n,
        "mutated": False,
        "stats": stats,
        "recommendations": recommendations,
    }


def render_model_insights_text(report: Mapping[str, Any]) -> str:
    """Render an `analyze_model_insights` report as concise human-readable text."""
    lines: list[str] = [
        f"Model Telemetry Insights (events scanned: {report.get('events_scanned', 0)}, "
        f"min_samples: {report.get('min_samples', 3)})"
    ]
    stats = report.get("stats") or []
    if not stats:
        lines.append("No selector outcome telemetry recorded yet.")
        return "\n".join(lines)

    for row in stats:
        cls_label = f" [{row['registered_class']}]" if row.get("registered_class") else ""
        lines.append(
            f"- {row['model_or_selector']}{cls_label} @ {row['capability_level']}: "
            f"{row['successes']}/{row['samples']} ok ({row['success_rate']:.0%}), "
            f"{row['failures']} fail, {row['escalations']} escalations"
        )

    recs = report.get("recommendations") or []
    if recs:
        lines.append("Reclassification Recommendations (read-only; config not modified):")
        for rec in recs:
            lines.append(f"  * [{rec['kind']}] {rec['reason']}")
    else:
        lines.append("No reclassification recommendations at current thresholds.")
    return "\n".join(lines)


__all__ = [
    "BUDGET_PROFILES",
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
    "BudgetProfileSpec",
    "CapabilityConfig",
    "CapabilityConfigError",
    "CapabilityDecision",
    "CapabilityGateError",
    "CapabilityRouter",
    "DEFAULT_BUDGET_PROFILE",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_GRANT_TTL_SEC",
    "DEFAULT_LEGACY_ALIASES",
    "DEFAULT_LOCAL_PATH",
    "DEFAULT_RUNTIME_SELECTORS",
    "DispatchDecision",
    "EFFORT_LEVELS",
    "EXIT_BLOCKED",
    "EXIT_OK",
    "EnvSessionIntrospector",
    "EscalationPlan",
    "EscalationStageSpec",
    "GrantVerificationResult",
    "LEVEL_RANK",
    "LevelSpec",
    "MAX_GRANT_TTL_SEC",
    "MODEL_CLASSES",
    "MODEL_INSIGHTS_SCHEMA_VERSION",
    "MatrixCell",
    "RANK_TO_LEVEL",
    "RUNTIME_MENU_SCHEMA_VERSION",
    "RuntimeMenu",
    "RuntimeMenuSelector",
    "STATUS_BLOCKED_BY_CAPABILITY",
    "STATUS_READY",
    "SelectorRecommendation",
    "SelectorSpec",
    "SessionEnvelope",
    "SessionIntrospectionResult",
    "SessionIntrospector",
    "TranscriptSessionIntrospector",
    "analyze_model_insights",
    "build_session_envelope",
    "default_selector_for_level",
    "default_selectors_for_runtime",
    "discover_transcript_path",
    "escalated_level",
    "introspect_session",
    "introspect_transcript_model",
    "list_introspectors",
    "load_capability_config",
    "load_runtime_menu",
    "normalize_budget_profile",
    "normalize_capability_level",
    "normalize_effort",
    "normalize_model_class",
    "parse_session_spec",
    "register_introspector",
    "register_runtime_menu",
    "render_model_insights_text",
    "reset_introspectors",
    "runtime_menu_path",
    "runtime_menu_to_selectors",
    "unregister_introspector",
]
