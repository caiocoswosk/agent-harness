"""
Read-Only Adaptive Workflow Insights Analyzer.

Analyzes local `events.jsonl` logs and Level 1 `WorkItem` records to surface
actionable, data-backed workflow suggestions without EVER mutating any workflow
definition or state file on disk.

Detected suggestion types:
  1. `skipped_stage`: an optional/skippable stage repeatedly skipped across items/events.
  2. `recurring_reclassification`: repeated workflow reclassifications (e.g. `bugfix -> feature`),
     including any common path clusters when touched paths are recorded.
  3. `emerging_pattern`: repeated manual/unassigned tasks sharing common path clusters
     that may merit a dedicated workflow.

Zero external dependencies — Python 3.10+ stdlib only.
"""

from __future__ import annotations

import json
import pathlib
import re
from collections import Counter, defaultdict
from typing import Any, Iterable, Mapping, Sequence

from .glob_match import normalize_pattern
from .workflows import WorkflowDefinition, WorkItem

INSIGHTS_SCHEMA_VERSION = 1

_SKIP_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "stage_skipped",
        "item_stage_skipped",
        "workflow_stage_skipped",
        "skipped",
    }
)

_RECLASSIFY_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "item_reclassified",
        "workflow_reclassified",
        "reclassified",
    }
)

_MANUAL_WORKFLOW_VALUES: frozenset[str] = frozenset(
    {"", "none", "manual", "adhoc", "ad-hoc", "unassigned"}
)

_TASK_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "task_created",
        "task_added",
        "task_registered",
        "task_claimed",
        "task_completed",
        "task_merged",
        "task_delivered",
        "manual_task",
    }
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# Input Normalization Helpers (Strictly Read-Only)
# ---------------------------------------------------------------------------


def _read_events(events_path: pathlib.Path | str | None) -> list[dict[str, Any]]:
    """Read valid JSON object records from an `events.jsonl` file, ignoring malformed lines."""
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


def _load_items(
    items: Sequence[WorkItem | Mapping[str, Any]] | pathlib.Path | str | None,
) -> list[dict[str, Any]]:
    """Normalize `WorkItem` instances, dicts, or an items directory into plain read-only dicts."""
    if items is None:
        return []

    if isinstance(items, (pathlib.Path, str)):
        path = pathlib.Path(items)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return [dict(data)] if isinstance(data, Mapping) else []
            except (OSError, json.JSONDecodeError):
                return []
        if path.is_dir():
            loaded: list[dict[str, Any]] = []
            for entry in sorted(path.glob("*.json")):
                try:
                    data = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(data, Mapping):
                    loaded.append(dict(data))
            return loaded
        return []

    result: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, WorkItem):
            result.append(item.to_dict())
        elif isinstance(item, Mapping):
            result.append(dict(item))
    return result


def _load_workflows(
    workflows: (
        Sequence[WorkflowDefinition | Mapping[str, Any]]
        | Mapping[str, WorkflowDefinition | Mapping[str, Any]]
        | None
    ),
) -> dict[str, WorkflowDefinition]:
    """Normalize optional workflow definitions into `{workflow_id: WorkflowDefinition}`."""
    if not workflows:
        return {}
    result: dict[str, WorkflowDefinition] = {}
    if isinstance(workflows, Mapping):
        for wf_id, raw_wf in workflows.items():
            if isinstance(raw_wf, WorkflowDefinition):
                result[raw_wf.workflow_id] = raw_wf
            elif isinstance(raw_wf, Mapping):
                wf = WorkflowDefinition.from_dict(raw_wf)
                result[wf.workflow_id] = wf
            else:
                continue
        return result

    for raw_wf in workflows:
        if isinstance(raw_wf, WorkflowDefinition):
            result[raw_wf.workflow_id] = raw_wf
        elif isinstance(raw_wf, Mapping):
            wf = WorkflowDefinition.from_dict(raw_wf)
            result[wf.workflow_id] = wf
    return result


def _extract_string_list(mapping: Mapping[str, Any], *keys: str) -> list[str]:
    """Extract a deduplicated list of non-empty strings from the first matching fields."""
    collected: list[str] = []
    seen: set[str] = set()
    for key in keys:
        raw = mapping.get(key)
        if not raw:
            continue
        values: Iterable[Any]
        if isinstance(raw, str):
            values = (raw,)
        elif isinstance(raw, (list, tuple, set, frozenset)):
            values = raw
        else:
            continue
        for item in values:
            val = str(item).strip()
            if val and val not in seen:
                seen.add(val)
                collected.append(val)
    return collected


def _path_to_cluster(raw_path: str) -> str:
    """
    Collapse a concrete path or glob into a stable directory cluster glob.

    Examples:
      - `docs/tcc/chapter1.tex` -> `docs/tcc/**`
      - `src/api/routes/users.py` -> `src/api/**`
      - `scripts/bench/run.py` -> `scripts/bench/**`
      - `tests/test_auth.py` -> `tests/**`
      - `docs/tcc/**` -> `docs/tcc/**`
      - `Makefile` -> `Makefile`
    """
    norm = normalize_pattern(str(raw_path))
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts:
        return ""

    # Strip trailing wildcard segments to inspect directory structure
    literal_prefix: list[str] = []
    has_wildcard = False
    for part in parts:
        if "*" in part or "?" in part or "[" in part:
            has_wildcard = True
            break
        literal_prefix.append(part)

    if not literal_prefix:
        return "**"

    if has_wildcard:
        # Pattern like `docs/tcc/**` or `src/api/*.py` -> keep up to first 2 literal dirs
        cluster_dirs = literal_prefix[:2]
        return "/".join(cluster_dirs) + "/**"

    # Concrete path without wildcards
    if len(literal_prefix) == 1:
        # Top-level file (e.g. `README.md`, `openapi.yaml`)
        return literal_prefix[0]

    # Exclude final filename segment, then take up to 2 leading directory segments
    dir_parts = literal_prefix[:-1]
    cluster_dirs = dir_parts[:2]
    return "/".join(cluster_dirs) + "/**"


def _suggest_workflow_slug(clusters: Sequence[str]) -> str:
    tokens: list[str] = []
    for cluster in clusters[:2]:
        base = cluster.removesuffix("/**").strip("/")
        slug = _SLUG_RE.sub("-", base.lower()).strip("-")
        if slug and slug not in tokens:
            tokens.append(slug)
    if not tokens:
        return "custom-pattern"
    combined = "-".join(tokens)
    if len(combined) > 36:
        combined = combined[:36].rstrip("-")
    return f"{combined}-flow" if len(tokens) == 1 else combined


# ---------------------------------------------------------------------------
# Individual Pattern Detectors
# ---------------------------------------------------------------------------


def _detect_skipped_stages(
    events: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    workflows: Mapping[str, WorkflowDefinition],
    min_occurrences: int,
) -> list[dict[str, Any]]:
    """Detect optional/skippable stages repeatedly skipped across items or events."""
    # Group by (workflow_id, stage_id) -> list of skip records
    grouped: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    seen_item_skips: set[tuple[str, str, str]] = set()
    workflow_item_counts: Counter[str] = Counter()

    for item in items:
        item_id = str(item.get("item_id", "")).strip()
        wf_id = str(item.get("workflow_id", "")).strip() or "unknown"
        if item_id:
            workflow_item_counts[wf_id] += 1

        stage_statuses = item.get("stage_statuses") or {}
        skipped_map = item.get("skipped_stages") or {}
        if isinstance(skipped_map, Mapping):
            for stage_id_raw, reason_raw in skipped_map.items():
                stage_id = str(stage_id_raw).strip()
                reason = str(reason_raw or "").strip()
                status_val = str(stage_statuses.get(stage_id, "")).strip().lower()
                # Ignore migration-generated grandfathered_skipped stages
                if status_val == "grandfathered_skipped" or reason.lower().startswith(
                    "grandfathered_skipped"
                ):
                    continue
                if not stage_id:
                    continue
                dedup_key = (wf_id, stage_id, item_id)
                if item_id and dedup_key in seen_item_skips:
                    continue
                if item_id:
                    seen_item_skips.add(dedup_key)
                grouped[(wf_id, stage_id)].append(
                    {"item_id": item_id, "reason": reason}
                )

        # Also inspect item.history in case a stage was skipped and later revisited
        history = item.get("history") or ()
        if isinstance(history, Sequence):
            for entry in history:
                if not isinstance(entry, Mapping):
                    continue
                if str(entry.get("event", "")).strip().lower() != "skipped":
                    continue
                stage_id = str(
                    entry.get("from_stage") or entry.get("stage") or entry.get("stage_id") or ""
                ).strip()
                if not stage_id:
                    continue
                reason = str(entry.get("reason", "")).strip()
                entry_wf = str(entry.get("workflow_id") or wf_id).strip() or "unknown"
                dedup_key = (entry_wf, stage_id, item_id)
                if item_id and dedup_key in seen_item_skips:
                    continue
                if item_id:
                    seen_item_skips.add(dedup_key)
                grouped[(entry_wf, stage_id)].append(
                    {"item_id": item_id, "reason": reason}
                )

    for ev in events:
        ev_name = str(ev.get("event", "")).strip().lower()
        if ev_name not in _SKIP_EVENT_NAMES:
            continue
        wf_id = str(ev.get("workflow_id", "")).strip() or "unknown"
        stage_id = str(
            ev.get("stage_id") or ev.get("stage") or ev.get("from_stage") or ""
        ).strip()
        if not stage_id:
            continue
        reason = str(ev.get("reason") or ev.get("skip_reason") or "").strip()
        if reason.lower().startswith("grandfathered_skipped"):
            continue
        item_id = str(ev.get("item_id", "")).strip()
        dedup_key = (wf_id, stage_id, item_id)
        if item_id and dedup_key in seen_item_skips:
            continue
        if item_id:
            seen_item_skips.add(dedup_key)
        grouped[(wf_id, stage_id)].append({"item_id": item_id, "reason": reason})

    suggestions: list[dict[str, Any]] = []
    for (wf_id, stage_id), records in sorted(grouped.items()):
        count = len(records)
        if count < min_occurrences:
            continue
        item_ids = sorted({r["item_id"] for r in records if r["item_id"]})
        reasons = sorted({r["reason"] for r in records if r["reason"]})[:5]

        wf_def = workflows.get(wf_id)
        stage_def = wf_def.get_stage(stage_id) if wf_def is not None else None
        is_optional = stage_def.is_skippable if stage_def is not None else True

        total_items = max(workflow_item_counts.get(wf_id, 0), len(item_ids))
        skip_rate = round(count / total_items, 2) if total_items > 0 else None

        action_hint = (
            f"Consider removing stage '{stage_id}' or splitting a leaner variant via "
            f"`agent-harness workflow edit {wf_id} --remove-stage {stage_id}`."
            if is_optional
            else f"Consider making stage '{stage_id}' optional or removing it from '{wf_id}'."
        )
        recommendation = (
            f"Stage '{stage_id}' in workflow '{wf_id}' was skipped {count} time(s). {action_hint}"
        )

        suggestions.append(
            {
                "type": "skipped_stage",
                "workflow_id": wf_id,
                "stage_id": stage_id,
                "occurrences": count,
                "is_optional": is_optional,
                "item_ids": item_ids,
                "reasons": reasons,
                "recommendation": recommendation,
                "evidence": {
                    "count": count,
                    "total_items_in_workflow": total_items,
                    "skip_rate": skip_rate,
                    "item_ids": item_ids,
                    "sample_reasons": reasons,
                },
            }
        )

    return suggestions


def _detect_recurring_reclassifications(
    events: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    min_occurrences: int,
) -> list[dict[str, Any]]:
    """Detect repeated reclassifications between workflows (e.g. `bugfix -> feature`)."""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    seen_records: set[tuple[str, str, str, str]] = set()

    def _add_record(
        from_wf: str,
        to_wf: str,
        *,
        item_id: str,
        reason: str,
        at: str,
        paths: Sequence[str],
    ) -> None:
        if not from_wf or not to_wf or from_wf == to_wf:
            return
        if item_id:
            dedup_key = (item_id, from_wf, to_wf, at)
            if dedup_key in seen_records:
                return
            seen_records.add(dedup_key)
        grouped[(from_wf, to_wf)].append(
            {
                "item_id": item_id,
                "reason": reason,
                "paths": list(paths),
            }
        )

    for item in items:
        item_id = str(item.get("item_id", "")).strip()
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        item_paths = _extract_string_list(
            meta, "touched_paths", "owned_paths", "paths", "watched_paths"
        )

        # Inspect item.history first (canonical record written by WorkItemStore.reclassify_item)
        history = item.get("history") or ()
        if isinstance(history, Sequence):
            for entry in history:
                if not isinstance(entry, Mapping):
                    continue
                if str(entry.get("event", "")).strip().lower() != "reclassified":
                    continue
                from_wf = str(entry.get("from_workflow", "")).strip()
                to_wf = str(entry.get("to_workflow", "")).strip()
                at = str(entry.get("at", "")).strip()
                reason = str(entry.get("reason", "")).strip()
                entry_paths = _extract_string_list(
                    entry, "touched_paths", "owned_paths", "paths", "watched_paths"
                )
                _add_record(
                    from_wf,
                    to_wf,
                    item_id=item_id,
                    reason=reason,
                    at=at,
                    paths=entry_paths or item_paths,
                )

        # Also check metadata.reclassifications (deduped against history via `at`)
        reclasses = meta.get("reclassifications") if isinstance(meta, Mapping) else None
        if isinstance(reclasses, Sequence):
            for rec in reclasses:
                if not isinstance(rec, Mapping):
                    continue
                from_wf = str(rec.get("from_workflow", "")).strip()
                to_wf = str(rec.get("to_workflow", "")).strip()
                at = str(rec.get("at", "")).strip()
                reason = str(rec.get("reason", "")).strip()
                rec_paths = _extract_string_list(
                    rec, "touched_paths", "owned_paths", "paths", "watched_paths"
                )
                _add_record(
                    from_wf,
                    to_wf,
                    item_id=item_id,
                    reason=reason,
                    at=at,
                    paths=rec_paths or item_paths,
                )

    for ev in events:
        ev_name = str(ev.get("event", "")).strip().lower()
        if ev_name not in _RECLASSIFY_EVENT_NAMES:
            continue
        from_wf = str(ev.get("from_workflow") or ev.get("source_workflow") or "").strip()
        to_wf = str(ev.get("to_workflow") or ev.get("target_workflow") or "").strip()
        item_id = str(ev.get("item_id", "")).strip()
        at = str(ev.get("at") or ev.get("ts") or "").strip()
        reason = str(ev.get("reason", "")).strip()
        paths = _extract_string_list(
            ev, "touched_paths", "owned_paths", "paths", "watched_paths", "files"
        )
        # If this item_id+pair was already loaded from items (even with a slightly different timestamp),
        # avoid double-counting when the exact pair already exists for that item_id.
        if item_id and any(
            k[0] == item_id and k[1] == from_wf and k[2] == to_wf for k in seen_records
        ):
            continue
        _add_record(
            from_wf,
            to_wf,
            item_id=item_id,
            reason=reason,
            at=at,
            paths=paths,
        )

    suggestions: list[dict[str, Any]] = []
    for (from_wf, to_wf), records in sorted(grouped.items()):
        count = len(records)
        if count < min_occurrences:
            continue

        item_ids = sorted({r["item_id"] for r in records if r["item_id"]})
        reasons = sorted({r["reason"] for r in records if r["reason"]})[:5]

        # Identify common path clusters shared across reclassified items
        cluster_counts: Counter[str] = Counter()
        for rec in records:
            clusters = {_path_to_cluster(p) for p in rec["paths"]}
            clusters.discard("")
            for cl in clusters:
                cluster_counts[cl] += 1

        path_threshold = max(2, (count + 1) // 2) if count >= 2 else 1
        common_paths = sorted(
            cl for cl, freq in cluster_counts.items() if freq >= path_threshold
        )

        path_clause = (
            f" (frequently touching {', '.join(common_paths)})" if common_paths else ""
        )
        recommendation = (
            f"{count} work item(s) were reclassified from '{from_wf}' to '{to_wf}'{path_clause}. "
            f"Consider tightening '{from_wf}' scope_guard/applies_to rules or creating a "
            f"dedicated intermediate workflow."
        )

        suggestions.append(
            {
                "type": "recurring_reclassification",
                "from_workflow": from_wf,
                "to_workflow": to_wf,
                "occurrences": count,
                "common_paths": common_paths,
                "item_ids": item_ids,
                "reasons": reasons,
                "recommendation": recommendation,
                "evidence": {
                    "count": count,
                    "from_workflow": from_wf,
                    "to_workflow": to_wf,
                    "common_paths": common_paths,
                    "item_ids": item_ids,
                    "sample_reasons": reasons,
                },
            }
        )

    return suggestions


def _detect_emerging_patterns(
    events: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    min_occurrences: int,
) -> list[dict[str, Any]]:
    """Detect repeated manual tasks sharing common path clusters."""
    # Map task_key -> {"paths": set[str], "clusters": set[str], "task_id": str}
    task_footprints: dict[str, dict[str, Any]] = {}
    anon_counter = 0

    for ev in events:
        ev_name = str(ev.get("event", "")).strip().lower()
        if ev_name in _SKIP_EVENT_NAMES or ev_name in _RECLASSIFY_EVENT_NAMES:
            continue

        wf_id = str(ev.get("workflow_id", "")).strip().lower()
        if wf_id not in _MANUAL_WORKFLOW_VALUES:
            continue

        paths = _extract_string_list(ev, "owned_paths", "touched_paths", "paths", "files")
        if not paths:
            continue

        task_id = str(ev.get("task_id", "")).strip()
        if not task_id and ev_name not in _TASK_EVENT_NAMES:
            continue

        if task_id:
            key = f"task:{task_id}"
        else:
            anon_counter += 1
            key = f"anon:{anon_counter}"

        entry = task_footprints.setdefault(
            key, {"task_id": task_id or key, "paths": set(), "clusters": set()}
        )
        for p in paths:
            norm = normalize_pattern(p)
            if norm:
                entry["paths"].add(norm)
            cluster = _path_to_cluster(p)
            if cluster:
                entry["clusters"].add(cluster)

    for item in items:
        wf_id = str(item.get("workflow_id", "")).strip().lower()
        if wf_id not in _MANUAL_WORKFLOW_VALUES:
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        paths = _extract_string_list(meta, "owned_paths", "touched_paths", "paths", "files")
        if not paths:
            continue
        item_id = str(item.get("item_id", "")).strip()
        if not item_id:
            anon_counter += 1
            item_id = f"item:{anon_counter}"
        key = f"item:{item_id}"
        entry = task_footprints.setdefault(
            key, {"task_id": item_id, "paths": set(), "clusters": set()}
        )
        for p in paths:
            norm = normalize_pattern(p)
            if norm:
                entry["paths"].add(norm)
            cluster = _path_to_cluster(p)
            if cluster:
                entry["clusters"].add(cluster)

    if len(task_footprints) < min_occurrences:
        return []

    # Step 1: find all single clusters meeting `min_occurrences`
    cluster_to_tasks: dict[str, set[str]] = defaultdict(set)
    for key, fp in task_footprints.items():
        for cl in fp["clusters"]:
            cluster_to_tasks[cl].add(key)

    frequent_clusters = {
        cl for cl, keys in cluster_to_tasks.items() if len(keys) >= min_occurrences
    }
    if not frequent_clusters:
        return []

    # Step 2: compute closed frequent cluster sets (intersection closure of task signatures)
    closed_sets: set[frozenset[str]] = set()
    for fp in task_footprints.values():
        sig = frozenset(fp["clusters"] & frequent_clusters)
        if not sig:
            continue
        new_candidates = {sig}
        for existing in closed_sets:
            inter = sig & existing
            if inter:
                new_candidates.add(inter)
        closed_sets.update(new_candidates)

    # Filter to candidate sets with support >= min_occurrences
    supported: dict[frozenset[str], set[str]] = {}
    for candidate in closed_sets:
        matching_keys = {
            key for key, fp in task_footprints.items() if candidate.issubset(fp["clusters"])
        }
        if len(matching_keys) >= min_occurrences:
            supported[candidate] = matching_keys

    # Keep only maximal frequent cluster sets (no strict superset also meets threshold)
    maximal: list[tuple[frozenset[str], set[str]]] = []
    for candidate, matching_keys in supported.items():
        if any(
            other != candidate and candidate.issubset(other) for other in supported
        ):
            continue
        maximal.append((candidate, matching_keys))

    maximal.sort(key=lambda pair: (-len(pair[1]), -len(pair[0]), sorted(pair[0])))

    suggestions: list[dict[str, Any]] = []
    for cluster_set, matching_keys in maximal:
        clusters = sorted(cluster_set)
        task_ids = sorted(task_footprints[k]["task_id"] for k in matching_keys)
        sample_paths = sorted(
            {
                p
                for k in matching_keys
                for p in task_footprints[k]["paths"]
                if _path_to_cluster(p) in cluster_set
            }
        )[:8]
        count = len(matching_keys)
        suggested_wf = _suggest_workflow_slug(clusters)
        cluster_display = " + ".join(clusters)
        recommendation = (
            f"{count} manual task(s) repeatedly touched {cluster_display}. "
            f"Consider codifying this pattern as a dedicated workflow "
            f"(e.g. `agent-harness workflow add {suggested_wf}`)."
        )

        suggestions.append(
            {
                "type": "emerging_pattern",
                "path_clusters": clusters,
                "occurrences": count,
                "task_ids": task_ids,
                "suggested_workflow_id": suggested_wf,
                "recommendation": recommendation,
                "evidence": {
                    "count": count,
                    "path_clusters": clusters,
                    "task_ids": task_ids,
                    "sample_paths": sample_paths,
                },
            }
        )

    return suggestions


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_workflow_insights(
    events_path: pathlib.Path | str | None,
    *,
    items: Sequence[WorkItem | Mapping[str, Any]] | pathlib.Path | str | None = None,
    workflows: (
        Sequence[WorkflowDefinition | Mapping[str, Any]]
        | Mapping[str, WorkflowDefinition | Mapping[str, Any]]
        | None
    ) = None,
    min_occurrences: int = 3,
) -> dict[str, Any]:
    """
    Analyze local `events.jsonl` and work items to surface actionable workflow insights.

    This function is strictly read-only and NEVER modifies workflows, items, or event logs.
    """
    threshold = int(min_occurrences)
    if threshold < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences!r}.")

    events = _read_events(events_path)
    normalized_items = _load_items(items)
    normalized_workflows = _load_workflows(workflows)

    skipped_suggestions = _detect_skipped_stages(
        events, normalized_items, normalized_workflows, threshold
    )
    reclass_suggestions = _detect_recurring_reclassifications(
        events, normalized_items, threshold
    )
    pattern_suggestions = _detect_emerging_patterns(
        events, normalized_items, threshold
    )

    all_suggestions = skipped_suggestions + reclass_suggestions + pattern_suggestions
    type_order = {
        "skipped_stage": 0,
        "recurring_reclassification": 1,
        "emerging_pattern": 2,
    }
    all_suggestions.sort(
        key=lambda s: (
            type_order.get(str(s.get("type", "")), 99),
            -int(s.get("occurrences", 0)),
            str(s.get("workflow_id") or s.get("from_workflow") or s.get("suggested_workflow_id") or ""),
            str(s.get("stage_id") or s.get("to_workflow") or ""),
        )
    )

    return {
        "schema_version": INSIGHTS_SCHEMA_VERSION,
        "min_occurrences": threshold,
        "events_analyzed": len(events),
        "items_analyzed": len(normalized_items),
        "workflows_checked": sorted(normalized_workflows.keys()),
        "suggestions": all_suggestions,
        "counts": {
            "total": len(all_suggestions),
            "skipped_stage": len(skipped_suggestions),
            "recurring_reclassification": len(reclass_suggestions),
            "emerging_pattern": len(pattern_suggestions),
        },
        "mutated": False,
    }


def render_insights_text(report: Mapping[str, Any]) -> str:
    """Render the structured dictionary returned by `analyze_workflow_insights()` as text."""
    suggestions = list(report.get("suggestions") or ())
    events_analyzed = int(report.get("events_analyzed", 0))
    items_analyzed = int(report.get("items_analyzed", 0))
    min_occ = int(report.get("min_occurrences", 3))

    lines: list[str] = [
        "Workflow Insights Report (advisory-only; no workflows modified)",
        f"Analyzed {events_analyzed} event(s) and {items_analyzed} work item(s) "
        f"(threshold: >= {min_occ} occurrence(s)).",
        "",
    ]

    if not suggestions:
        lines.append(
            "No recurring workflow friction or emerging path patterns met the threshold."
        )
        return "\n".join(lines) + "\n"

    labels = {
        "skipped_stage": "Skipped Stage",
        "recurring_reclassification": "Recurring Reclassification",
        "emerging_pattern": "Emerging Pattern",
    }

    for idx, suggestion in enumerate(suggestions, start=1):
        stype = str(suggestion.get("type", "insight"))
        label = labels.get(stype, stype)
        occ = int(suggestion.get("occurrences", 0))
        rec = str(suggestion.get("recommendation", "")).strip()

        lines.append(f"{idx}. [{label}] (occurrences={occ})")
        if stype == "skipped_stage":
            wf_id = suggestion.get("workflow_id", "unknown")
            stage_id = suggestion.get("stage_id", "unknown")
            lines.append(f"   Workflow: {wf_id} | Stage: {stage_id}")
        elif stype == "recurring_reclassification":
            src = suggestion.get("from_workflow", "unknown")
            dst = suggestion.get("to_workflow", "unknown")
            common = suggestion.get("common_paths") or ()
            extra = f" | Common paths: {', '.join(common)}" if common else ""
            lines.append(f"   Transition: {src} -> {dst}{extra}")
        elif stype == "emerging_pattern":
            clusters = suggestion.get("path_clusters") or ()
            suggested = suggestion.get("suggested_workflow_id", "")
            lines.append(
                f"   Path clusters: {', '.join(clusters)} | Suggested workflow: {suggested}"
            )

        if rec:
            lines.append(f"   Recommendation: {rec}")
        lines.append("")

    return "\n".join(lines).rstrip("\n") + "\n"


__all__ = [
    "INSIGHTS_SCHEMA_VERSION",
    "analyze_workflow_insights",
    "render_insights_text",
]
