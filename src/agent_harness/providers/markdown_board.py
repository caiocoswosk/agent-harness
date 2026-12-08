"""
Docs-as-Code TaskBoardProvider storing one atomic Markdown file per task.

Each task is persisted at `<tasks_dir>/<task_id>.md` with deterministic YAML
frontmatter and a Markdown body. Uses Python 3 stdlib only (no PyYAML) and
POSIX umask-respecting atomic writes from `core.glob_match`.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from typing import TYPE_CHECKING, Any, Mapping

from agent_harness.core.glob_match import atomic_write_text
from agent_harness.core.ports import (
    ProviderConfigError,
    TaskNotFoundError,
    TaskSpec,
    TaskStatus,
)

if TYPE_CHECKING:
    from agent_harness.providers.registry import ProviderURI


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BARE_SAFE_RE = re.compile(r"^[A-Za-z0-9_./@+-]+$")
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NATURAL_SPLIT_RE = re.compile(r"([0-9]+)")

_YAML_RESERVED = frozenset(
    {"null", "~", "true", "false", "yes", "no", "on", "off", ".inf", "-.inf", ".nan"}
)

_FRONTMATTER_KEYS: tuple[str, ...] = (
    "id",
    "title",
    "phase",
    "kind",
    "capability",
    "status",
    "depends_on",
    "owned_paths",
    "readonly_paths",
    "exclusive_resources",
    "verify_commands",
    "dod",
    "request",
    "plan_doc",
    "merge_commit",
    "max_iterations",
    "timeout_sec",
    "heartbeat_ttl_sec",
    "metadata",
)

_OPTIONAL_V2_FRONTMATTER_KEYS: tuple[str, ...] = (
    "repo",
    "cross_repo_refs",
    "workflow_id",
    "pr_url",
    "pr_number",
    "delivery_status",
)

_STANDARD_SPEC_KEYS = frozenset(_FRONTMATTER_KEYS) | frozenset(_OPTIONAL_V2_FRONTMATTER_KEYS)

_LEGACY_EFFORT_TO_CAPABILITY: Mapping[str, str] = {
    "low": "L2",
    "medium": "L3",
    "high": "L4",
}

_LEGACY_KNOWN_TASK_KEYS = frozenset(
    {
        "id",
        "title",
        "phase",
        "kind",
        "capability",
        "effort",
        "models",
        "depends_on",
        "owned_paths",
        "readonly_paths",
        "exclusive_resources",
        "verify_commands",
        "dod",
        "status",
        "request",
        "plan_doc",
        "merge_commit",
        "body",
        "max_iterations",
        "timeout_sec",
        "heartbeat_ttl_sec",
        "max_attempts",
        "isolation",
        "metadata",
        "repo",
        "cross_repo_refs",
        "workflow_id",
        "pr_url",
        "pr_number",
        "delivery_status",
    }
)


def _validate_task_id(task_id: str) -> str:
    cleaned = str(task_id).strip()
    if not cleaned or ".." in cleaned or not _TASK_ID_RE.match(cleaned):
        raise ValueError(f"Invalid task ID: {task_id!r}")
    return cleaned


def _natural_sort_key(task_id: str) -> tuple[tuple[int, Any], ...]:
    parts = _NATURAL_SPLIT_RE.split(task_id)
    key: list[tuple[int, Any]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


# ---------------------------------------------------------------------------
# Deterministic Stdlib YAML Frontmatter Serializer
# ---------------------------------------------------------------------------


def _is_safe_bare_str(value: str) -> bool:
    if not value:
        return False
    if value.lower() in _YAML_RESERVED:
        return False
    if value[0] in ("-", "+", ".", "@"):
        return False
    if _INT_RE.match(value) or _FLOAT_RE.match(value):
        return False
    return _BARE_SAFE_RE.match(value) is not None


def _format_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if _is_safe_bare_str(text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _format_yaml_key(key: str) -> str:
    text = str(key)
    if _is_safe_bare_str(text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _emit_yaml_value(value: Any, indent: int, lines: list[str]) -> None:
    prefix = " " * indent
    if isinstance(value, Mapping):
        if not value:
            lines[-1] = f"{lines[-1]} {{}}"
            return
        for k in sorted(value.keys(), key=str):
            v = value[k]
            key_str = _format_yaml_key(str(k))
            if isinstance(v, (Mapping, list, tuple)):
                if not v:
                    empty = "{}" if isinstance(v, Mapping) else "[]"
                    lines.append(f"{prefix}{key_str}: {empty}")
                else:
                    lines.append(f"{prefix}{key_str}:")
                    _emit_yaml_value(v, indent + 2, lines)
            else:
                lines.append(f"{prefix}{key_str}: {_format_yaml_scalar(v)}")
        return

    if isinstance(value, (list, tuple)):
        if not value:
            lines[-1] = f"{lines[-1]} []"
            return
        for item in value:
            if isinstance(item, Mapping):
                if not item:
                    lines.append(f"{prefix}- {{}}")
                else:
                    sorted_items = sorted(item.items(), key=lambda kv: str(kv[0]))
                    first_k, first_v = sorted_items[0]
                    first_key = _format_yaml_key(str(first_k))
                    if isinstance(first_v, (Mapping, list, tuple)):
                        if not first_v:
                            empty = "{}" if isinstance(first_v, Mapping) else "[]"
                            lines.append(f"{prefix}- {first_key}: {empty}")
                        else:
                            lines.append(f"{prefix}- {first_key}:")
                            _emit_yaml_value(first_v, indent + 4, lines)
                    else:
                        lines.append(f"{prefix}- {first_key}: {_format_yaml_scalar(first_v)}")
                    for rest_k, rest_v in sorted_items[1:]:
                        rk = _format_yaml_key(str(rest_k))
                        if isinstance(rest_v, (Mapping, list, tuple)):
                            if not rest_v:
                                empty = "{}" if isinstance(rest_v, Mapping) else "[]"
                                lines.append(f"{prefix}  {rk}: {empty}")
                            else:
                                lines.append(f"{prefix}  {rk}:")
                                _emit_yaml_value(rest_v, indent + 4, lines)
                        else:
                            lines.append(f"{prefix}  {rk}: {_format_yaml_scalar(rest_v)}")
            elif isinstance(item, (list, tuple)):
                if not item:
                    lines.append(f"{prefix}- []")
                else:
                    lines.append(f"{prefix}-")
                    _emit_yaml_value(item, indent + 2, lines)
            else:
                lines.append(f"{prefix}- {_format_yaml_scalar(item)}")
        return

    lines[-1] = f"{lines[-1]} {_format_yaml_scalar(value)}"


def serialize_task_markdown(task: TaskSpec) -> str:
    """Serialize a `TaskSpec` into deterministic YAML frontmatter + Markdown body."""
    _validate_task_id(task.id)
    data = task.to_dict()
    lines: list[str] = ["---"]
    ordered_keys = (*_FRONTMATTER_KEYS[:-1], *_OPTIONAL_V2_FRONTMATTER_KEYS, _FRONTMATTER_KEYS[-1])
    for key in ordered_keys:
        value = data.get(key)
        if key == "metadata" and not value:
            continue
        if key in _OPTIONAL_V2_FRONTMATTER_KEYS:
            if value is None or value == "" or value == [] or value == ():
                continue
            if isinstance(value, str) and not value.strip():
                continue
        if isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                _emit_yaml_value(value, 2, lines)
        elif isinstance(value, Mapping):
            lines.append(f"{key}:")
            _emit_yaml_value(value, 2, lines)
        else:
            lines.append(f"{key}: {_format_yaml_scalar(value)}")
    lines.append("---")

    frontmatter = "\n".join(lines) + "\n"
    if not task.body:
        return frontmatter
    body = task.body.replace("\r\n", "\n").rstrip("\n")
    if not body:
        return frontmatter
    return f"{frontmatter}\n{body}\n"


# ---------------------------------------------------------------------------
# Deterministic Stdlib YAML Frontmatter Parser
# ---------------------------------------------------------------------------


def _strip_inline_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (idx == 0 or raw[idx - 1].isspace()):
                return raw[:idx].rstrip()
    return raw.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "'":
            in_single = True
            buf.append(ch)
        elif ch in ("[", "{"):
            depth += 1
            buf.append(ch)
        elif ch in ("]", "}"):
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _find_key_colon(line: str) -> int:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == ":" and (idx + 1 == len(line) or line[idx + 1].isspace()):
                return idx
    return -1


def _parse_yaml_scalar(raw: str) -> Any:
    text = _strip_inline_comment(raw).strip()
    if not text:
        return None
    if text[0] == '"' and len(text) >= 2 and text[-1] == '"':
        return json.loads(text)
    if text[0] == "'" and len(text) >= 2 and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if text == "[]":
        return []
    if text == "{}":
        return {}
    if text.startswith("[") and text.endswith("]"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            inner = text[1:-1].strip()
            if not inner:
                return []
            return [_parse_yaml_scalar(item) for item in _split_flow_items(inner)]
    if text.startswith("{") and text.endswith("}"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            inner = text[1:-1].strip()
            if not inner:
                return {}
            result: dict[str, Any] = {}
            for pair in _split_flow_items(inner):
                colon = _find_key_colon(pair)
                if colon < 0:
                    raise ValueError(f"Invalid flow mapping entry: {pair!r}")
                k = str(_parse_yaml_scalar(pair[:colon]))
                v = _parse_yaml_scalar(pair[colon + 1 :])
                result[k] = v
            return result

    lowered = text.lower()
    if lowered in ("null", "~"):
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _skip_blank_and_comments(lines: list[str], idx: int) -> int:
    n = len(lines)
    while idx < n:
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
        else:
            break
    return idx


def _parse_block_scalar(lines: list[str], idx: int, parent_indent: int, indicator: str) -> tuple[str, int]:
    folded = indicator.startswith(">")
    chomp = indicator[1:] if len(indicator) > 1 else ""
    n = len(lines)
    block_lines: list[str] = []
    block_indent: int | None = None

    while idx < n:
        line = lines[idx]
        if not line.strip():
            block_lines.append("")
            idx += 1
            continue
        ind = _line_indent(line)
        if ind <= parent_indent:
            break
        if block_indent is None:
            block_indent = ind
        block_lines.append(line[block_indent:] if len(line) >= block_indent else "")
        idx += 1

    if folded:
        out_parts: list[str] = []
        for bl in block_lines:
            if bl == "":
                out_parts.append("\n")
            elif out_parts and not out_parts[-1].endswith("\n"):
                out_parts.append(" " + bl)
            else:
                out_parts.append(bl)
        text = "".join(out_parts)
    else:
        text = "\n".join(block_lines)

    if chomp == "-":
        text = text.rstrip("\n")
    elif chomp == "+":
        text = text + "\n"
    else:
        text = text.rstrip("\n") + ("\n" if block_lines else "")
    return text, idx


def _parse_yaml_block(lines: list[str], idx: int, min_indent: int) -> tuple[Any, int]:
    idx = _skip_blank_and_comments(lines, idx)
    if idx >= len(lines):
        return None, idx
    ind = _line_indent(lines[idx])
    if ind < min_indent:
        return None, idx
    stripped = lines[idx][ind:]
    if stripped == "-" or stripped.startswith("- "):
        return _parse_yaml_list(lines, idx, ind)
    return _parse_yaml_mapping(lines, idx, ind)


def _parse_yaml_list(lines: list[str], idx: int, base_indent: int) -> tuple[list[Any], int]:
    result: list[Any] = []
    n = len(lines)
    while idx < n:
        idx = _skip_blank_and_comments(lines, idx)
        if idx >= n:
            break
        ind = _line_indent(lines[idx])
        if ind < base_indent:
            break
        if ind > base_indent:
            raise ValueError(f"Unexpected indentation in YAML sequence at line {idx + 1}")
        stripped = lines[idx][ind:]
        if not (stripped == "-" or stripped.startswith("- ")):
            break

        rest = stripped[1:].lstrip(" ")
        idx += 1
        if not rest or rest.startswith("#"):
            next_idx = _skip_blank_and_comments(lines, idx)
            if next_idx < n and _line_indent(lines[next_idx]) > base_indent:
                val, idx = _parse_yaml_block(lines, next_idx, base_indent + 1)
                result.append(val)
            else:
                result.append(None)
            continue

        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            val, idx = _parse_block_scalar(lines, idx, base_indent, rest)
            result.append(val)
            continue

        # Support inline mapping entry starting on the `- key: val` line
        colon = _find_key_colon(rest)
        if colon > 0 and not rest.startswith(("{", "[")):
            item_indent = base_indent + 2
            synthetic = (" " * item_indent) + rest
            # Temporarily parse this item plus any following lines at >= item_indent
            sub_lines = [synthetic]
            while idx < n:
                nxt = lines[idx]
                if not nxt.strip() or nxt.strip().startswith("#"):
                    sub_lines.append(nxt)
                    idx += 1
                    continue
                if _line_indent(nxt) >= item_indent:
                    sub_lines.append(nxt)
                    idx += 1
                else:
                    break
            mapping_val, _ = _parse_yaml_mapping(sub_lines, 0, item_indent)
            result.append(mapping_val)
            continue

        result.append(_parse_yaml_scalar(rest))
    return result, idx


def _parse_yaml_mapping(lines: list[str], idx: int, base_indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    n = len(lines)
    while idx < n:
        idx = _skip_blank_and_comments(lines, idx)
        if idx >= n:
            break
        ind = _line_indent(lines[idx])
        if ind < base_indent:
            break
        if ind > base_indent:
            raise ValueError(f"Unexpected indentation in YAML mapping at line {idx + 1}")
        stripped = lines[idx][ind:]
        if stripped == "-" or stripped.startswith("- "):
            break

        colon = _find_key_colon(stripped)
        if colon < 0:
            raise ValueError(f"Invalid YAML mapping line {idx + 1}: {stripped!r}")

        raw_key = stripped[:colon].strip()
        key = str(_parse_yaml_scalar(raw_key))
        rest = stripped[colon + 1 :].strip()
        idx += 1

        if not rest or rest.startswith("#"):
            next_idx = _skip_blank_and_comments(lines, idx)
            if next_idx < n and _line_indent(lines[next_idx]) > base_indent:
                val, idx = _parse_yaml_block(lines, next_idx, base_indent + 1)
                result[key] = val
            else:
                result[key] = None
        elif rest in ("|", "|-", "|+", ">", ">-", ">+"):
            val, idx = _parse_block_scalar(lines, idx, base_indent, rest)
            result[key] = val
        else:
            result[key] = _parse_yaml_scalar(rest)
    return result, idx


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Split and parse YAML frontmatter and Markdown body from a document string."""
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("Task Markdown document must begin with '---' YAML frontmatter delimiter")

    closing_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            closing_idx = i
            break
    if closing_idx is None:
        raise ValueError("Unterminated YAML frontmatter (missing closing '---')")

    fm_lines = lines[1:closing_idx]
    parsed, _ = _parse_yaml_mapping(fm_lines, 0, 0)

    body_lines = lines[closing_idx + 1 :]
    if body_lines and body_lines[0] == "":
        body_lines = body_lines[1:]
    body = "\n".join(body_lines)
    if body.endswith("\n"):
        body = body[:-1]
    return parsed, body


def parse_task_markdown(content: str, *, source: str = "<memory>") -> TaskSpec:
    """Parse a per-task Markdown file string into an immutable `TaskSpec`."""
    try:
        fm, body = parse_frontmatter(content)
    except ValueError as exc:
        raise ValueError(f"Failed to parse task Markdown ({source}): {exc}") from exc

    if "id" not in fm or not fm["id"]:
        raise ValueError(f"Task Markdown ({source}) missing required 'id' field")
    if "title" not in fm or fm["title"] is None:
        raise ValueError(f"Task Markdown ({source}) missing required 'title' field")

    metadata: dict[str, Any] = {}
    if isinstance(fm.get("metadata"), Mapping):
        metadata.update(fm["metadata"])
    for key, val in fm.items():
        if key not in _STANDARD_SPEC_KEYS:
            metadata[key] = val

    raw_cross_refs = fm.get("cross_repo_refs")
    if isinstance(raw_cross_refs, str):
        cleaned_ref = raw_cross_refs.strip()
        cross_repo_refs_val: tuple[str, ...] = (cleaned_ref,) if cleaned_ref else ()
    elif isinstance(raw_cross_refs, (list, tuple)):
        cross_repo_refs_val = tuple(
            str(r).strip() for r in raw_cross_refs if r is not None and str(r).strip()
        )
    else:
        cross_repo_refs_val = ()

    payload: dict[str, Any] = {
        "id": _validate_task_id(str(fm["id"])),
        "title": str(fm["title"]),
        "phase": "" if fm.get("phase") is None else str(fm["phase"]),
        "kind": "feature" if fm.get("kind") is None else str(fm["kind"]),
        "capability": "L3" if fm.get("capability") is None else str(fm["capability"]),
        "depends_on": fm.get("depends_on") or (),
        "owned_paths": fm.get("owned_paths") or (),
        "readonly_paths": fm.get("readonly_paths") or (),
        "exclusive_resources": fm.get("exclusive_resources") or (),
        "verify_commands": fm.get("verify_commands") or (),
        "dod": fm.get("dod") or (),
        "status": fm.get("status") or TaskStatus.PENDING.value,
        "request": "" if fm.get("request") is None else str(fm["request"]),
        "plan_doc": "" if fm.get("plan_doc") is None else str(fm["plan_doc"]),
        "merge_commit": fm.get("merge_commit"),
        "body": body,
        "max_iterations": 10 if fm.get("max_iterations") is None else int(fm["max_iterations"]),
        "timeout_sec": 900 if fm.get("timeout_sec") is None else int(fm["timeout_sec"]),
        "heartbeat_ttl_sec": (
            240 if fm.get("heartbeat_ttl_sec") is None else int(fm["heartbeat_ttl_sec"])
        ),
        "metadata": metadata,
        "repo": "" if fm.get("repo") is None else str(fm["repo"]).strip(),
        "cross_repo_refs": cross_repo_refs_val,
        "workflow_id": "" if fm.get("workflow_id") is None else str(fm["workflow_id"]),
        "pr_url": "" if fm.get("pr_url") is None else str(fm["pr_url"]),
        "pr_number": None if fm.get("pr_number") is None else int(fm["pr_number"]),
        "delivery_status": "" if fm.get("delivery_status") is None else str(fm["delivery_status"]),
    }
    return TaskSpec.from_dict(payload)


# ---------------------------------------------------------------------------
# Lossless Legacy JSON Importer (tasks.json + state.json)
# ---------------------------------------------------------------------------


def _render_legacy_body(raw_task: Mapping[str, Any], raw_state: Mapping[str, Any] | None) -> str:
    existing_body = raw_task.get("body")
    if isinstance(existing_body, str) and existing_body.strip():
        return existing_body.replace("\r\n", "\n").rstrip("\n")

    task_id = str(raw_task["id"])
    title = str(raw_task["title"])
    sections: list[str] = [f"# {task_id} — {title}"]

    request = raw_task.get("request")
    if request:
        sections.append(f"> Request: {request}")

    plan_doc = raw_task.get("plan_doc")
    if plan_doc:
        sections.append(f"## Plan Reference\n\n- `{plan_doc}`")

    dod = raw_task.get("dod") or []
    if dod:
        status_done = bool(raw_state and str(raw_state.get("status", "")).lower() in ("done", "merged"))
        marker = "x" if status_done else " "
        items = "\n".join(f"- [{marker}] {item}" for item in dod)
        sections.append(f"## Definition of Done\n\n{items}")

    if raw_state and raw_state.get("summary"):
        sections.append(f"## Completion Summary\n\n{raw_state['summary']}")

    return "\n\n".join(sections)


def legacy_task_to_spec(
    raw_task: Mapping[str, Any],
    raw_state: Mapping[str, Any] | None = None,
) -> TaskSpec:
    """Losslessly convert a legacy `.harness/tasks.json` entry (+ optional `state.json` entry) to `TaskSpec`."""
    task_id = _validate_task_id(str(raw_task["id"]))
    effort = raw_task.get("effort")
    capability = str(
        raw_task.get("capability")
        or _LEGACY_EFFORT_TO_CAPABILITY.get(str(effort or "").lower(), "L3")
    )

    merge_commit: str | None = raw_task.get("merge_commit")
    status_raw: Any = raw_task.get("status", TaskStatus.PENDING.value)

    if raw_state:
        if raw_state.get("merge_commit"):
            merge_commit = str(raw_state["merge_commit"])
        st_status = str(raw_state.get("status") or status_raw).strip().lower()
        if st_status == "done" and merge_commit:
            status_raw = TaskStatus.MERGED
        else:
            status_raw = st_status

    metadata: dict[str, Any] = {}
    if isinstance(raw_task.get("metadata"), Mapping):
        metadata.update(raw_task["metadata"])
    if effort is not None:
        metadata["legacy_effort"] = str(effort)
    if raw_task.get("models") is not None:
        metadata["legacy_models"] = dict(raw_task["models"])
    if raw_task.get("max_attempts") is not None:
        metadata["max_attempts"] = int(raw_task["max_attempts"])
    if raw_task.get("isolation") is not None:
        metadata["isolation"] = str(raw_task["isolation"])

    for extra_k, extra_v in raw_task.items():
        if extra_k not in _LEGACY_KNOWN_TASK_KEYS:
            metadata[extra_k] = extra_v

    if raw_state:
        legacy_state: dict[str, Any] = {}
        for st_key in (
            "attempt",
            "iterations",
            "summary",
            "completed_at",
            "merged_at",
            "blocked_reason",
            "last_verification",
            "completed_worktree",
            "error_history",
            "base_effort",
            "current_effort",
        ):
            val = raw_state.get(st_key)
            if val is not None and val != []:
                legacy_state[st_key] = val
        if legacy_state:
            metadata["legacy_state"] = legacy_state

    return TaskSpec(
        id=task_id,
        title=str(raw_task["title"]),
        phase=str(raw_task.get("phase", "")),
        kind=str(raw_task.get("kind") or "feature"),
        capability=capability,
        depends_on=tuple(str(d) for d in (raw_task.get("depends_on") or ())),
        owned_paths=tuple(str(p) for p in (raw_task.get("owned_paths") or ())),
        readonly_paths=tuple(str(p) for p in (raw_task.get("readonly_paths") or ())),
        exclusive_resources=tuple(str(r) for r in (raw_task.get("exclusive_resources") or ())),
        verify_commands=tuple(str(c) for c in (raw_task.get("verify_commands") or ())),
        dod=tuple(str(d) for d in (raw_task.get("dod") or ())),
        status=TaskStatus.coerce(status_raw),
        request=str(raw_task.get("request") or ""),
        plan_doc=str(raw_task.get("plan_doc") or ""),
        merge_commit=merge_commit,
        body=_render_legacy_body(raw_task, raw_state),
        max_iterations=int(raw_task.get("max_iterations", 10)),
        timeout_sec=int(raw_task.get("timeout_sec", 900)),
        heartbeat_ttl_sec=int(raw_task.get("heartbeat_ttl_sec", 240)),
        metadata=metadata,
        repo=str(raw_task.get("repo") or "").strip(),
        cross_repo_refs=(
            (str(raw_task["cross_repo_refs"]).strip(),)
            if isinstance(raw_task.get("cross_repo_refs"), str) and str(raw_task["cross_repo_refs"]).strip()
            else tuple(
                str(r).strip()
                for r in (raw_task.get("cross_repo_refs") or ())
                if r is not None and str(r).strip()
            )
        ),
        workflow_id=str(raw_task.get("workflow_id") or ""),
        pr_url=str((raw_state or {}).get("pr_url") or raw_task.get("pr_url") or ""),
        pr_number=(
            int(raw_state["pr_number"])
            if raw_state and raw_state.get("pr_number") is not None
            else (int(raw_task["pr_number"]) if raw_task.get("pr_number") is not None else None)
        ),
        delivery_status=str((raw_state or {}).get("delivery_status") or raw_task.get("delivery_status") or ""),
    )


def legacy_to_task_specs(
    tasks_data: Mapping[str, Any],
    state_data: Mapping[str, Any] | None = None,
) -> list[TaskSpec]:
    """Convert parsed legacy `tasks.json` (+ optional `state.json`) payloads to `TaskSpec`s."""
    raw_tasks = tasks_data.get("tasks")
    if not isinstance(raw_tasks, list):
        raise ValueError("Legacy tasks.json payload must contain a 'tasks' list")
    state_tasks: Mapping[str, Any] = {}
    if state_data and isinstance(state_data.get("tasks"), Mapping):
        state_tasks = state_data["tasks"]

    specs: list[TaskSpec] = []
    for raw_task in raw_tasks:
        if not isinstance(raw_task, Mapping):
            continue
        tid = str(raw_task["id"])
        raw_state = state_tasks.get(tid) if isinstance(state_tasks.get(tid), Mapping) else None
        specs.append(legacy_task_to_spec(raw_task, raw_state))
    specs.sort(key=lambda t: _natural_sort_key(t.id))
    return specs


# ---------------------------------------------------------------------------
# MarkdownBoardProvider (TaskBoardProvider implementation)
# ---------------------------------------------------------------------------


class MarkdownBoardProvider:
    """
    Default Docs-as-Code `TaskBoardProvider` storing 1 Markdown file per task
    at `<tasks_dir>/<task_id>.md`.
    """

    def __init__(
        self,
        tasks_dir: pathlib.Path | str,
        *,
        create_dir: bool = False,
    ) -> None:
        self._tasks_dir = pathlib.Path(tasks_dir)
        if create_dir:
            self._tasks_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_uri(
        cls,
        uri: ProviderURI,
        *,
        root: pathlib.Path | None = None,
    ) -> MarkdownBoardProvider:
        target = (uri.target or "docs/tasks").strip()
        if not target:
            raise ProviderConfigError(f"Empty target path in markdown URI: {uri.raw!r}")
        target_path = pathlib.Path(target)
        if target_path.is_absolute():
            resolved = target_path
        elif root is not None:
            resolved = pathlib.Path(root) / target_path
        else:
            resolved = target_path

        create_flag = str(uri.params.get("create", "")).strip().lower() in ("1", "true", "yes")
        return cls(resolved, create_dir=create_flag)

    @property
    def tasks_dir(self) -> pathlib.Path:
        return self._tasks_dir

    def task_path(self, task_id: str) -> pathlib.Path:
        valid_id = _validate_task_id(task_id)
        return self._tasks_dir / f"{valid_id}.md"

    def list_tasks(self) -> list[TaskSpec]:
        if not self._tasks_dir.is_dir():
            return []
        tasks: list[TaskSpec] = []
        for path in sorted(self._tasks_dir.glob("*.md")):
            if path.name.upper() == "README.MD":
                continue
            content = path.read_text(encoding="utf-8")
            tasks.append(parse_task_markdown(content, source=str(path)))
        tasks.sort(key=lambda t: _natural_sort_key(t.id))
        return tasks

    def get_task(self, task_id: str) -> TaskSpec | None:
        path = self.task_path(task_id)
        if not path.is_file():
            return None
        return parse_task_markdown(path.read_text(encoding="utf-8"), source=str(path))

    def save_task(self, task: TaskSpec) -> TaskSpec:
        path = self.task_path(task.id)
        rendered = serialize_task_markdown(task)
        atomic_write_text(path, rendered)
        return task

    def delete_task(self, task_id: str) -> bool:
        path = self.task_path(task_id)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False

    def update_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        merge_commit: str | None = None,
    ) -> TaskSpec:
        existing = self.get_task(task_id)
        if existing is None:
            raise TaskNotFoundError(f"Task {task_id!r} not found in {self._tasks_dir}")
        coerced = TaskStatus.coerce(status)
        resolved_commit = merge_commit if merge_commit is not None else existing.merge_commit
        updated = dataclasses.replace(
            existing,
            status=coerced,
            merge_commit=resolved_commit,
        )
        return self.save_task(updated)

    def import_legacy_json(
        self,
        tasks_json_path: pathlib.Path | str,
        state_json_path: pathlib.Path | str | None = None,
        *,
        overwrite: bool = True,
    ) -> list[TaskSpec]:
        """
        Losslessly import legacy `.harness/tasks.json` (and optional `state.json`)
        into per-task Markdown files under `self.tasks_dir`.
        """
        t_path = pathlib.Path(tasks_json_path)
        tasks_data = json.loads(t_path.read_text(encoding="utf-8"))
        state_data: Mapping[str, Any] | None = None
        if state_json_path is not None:
            s_path = pathlib.Path(state_json_path)
            if s_path.is_file():
                state_data = json.loads(s_path.read_text(encoding="utf-8"))

        specs = legacy_to_task_specs(tasks_data, state_data)
        self._tasks_dir.mkdir(parents=True, exist_ok=True)
        written: list[TaskSpec] = []
        for spec in specs:
            target = self.task_path(spec.id)
            if not overwrite and target.exists():
                written.append(self.get_task(spec.id) or spec)
                continue
            written.append(self.save_task(spec))
        return written
