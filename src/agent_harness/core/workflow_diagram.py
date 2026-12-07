"""
Mermaid Flowchart Compiler, Markdown Workflow Renderer & Bundled Workflow Presets.

Provides:
  - `compile_mermaid(workflow, *, item=None, live=False) -> str`:
      Compiles any `WorkflowDefinition` into valid GitHub/VS Code Mermaid `flowchart TD`
      with properly quoted and escaped node labels, actors, capabilities, required artifacts,
      gates, `next` edges, `on_reject` dashed edges, and optional live item status classes
      (`:::done`, `:::active`, `:::blocked`, `:::skipped`, `:::pending` + `classDef` lines).
  - `render_workflow_markdown(workflow, *, item=None, live=False) -> str`:
      Generates a complete `WORKFLOW.md` with embedded Mermaid block, stage table
      (actor, artifacts, gates, verification, delivery, transitions), and scope guard summary.
  - Bundled preset helpers:
      `PRESETS_DIR`, `list_workflow_presets()`, `load_workflow_preset(name)`.

Zero external dependencies — Python 3.10+ stdlib only.
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any, Mapping

from .workflows import (
    TERMINAL_STAGE_IDS,
    WorkflowDefinition,
    WorkflowGate,
    WorkflowNotFoundError,
    WorkflowStage,
    WorkflowValidationError,
    WorkItem,
    assert_valid_workflow,
)

PRESETS_DIR: pathlib.Path = (
    pathlib.Path(__file__).resolve().parents[1] / "data" / "workflow_presets"
)

LIVE_STATUS_CLASSES: tuple[str, ...] = (
    "done",
    "active",
    "blocked",
    "skipped",
    "pending",
)

MERMAID_CLASS_DEFS: Mapping[str, str] = {
    "done": "fill:#d1fae5,stroke:#059669,color:#065f46",
    "active": "fill:#fef3c7,stroke:#d97706,color:#92400e",
    "blocked": "fill:#fee2e2,stroke:#dc2626,color:#991b1b",
    "skipped": "fill:#e0e7ff,stroke:#6366f1,color:#3730a3,stroke-dasharray: 4 2",
    "pending": "fill:#f3f4f6,stroke:#6b7280,color:#374151",
}

_NON_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]")


# ---------------------------------------------------------------------------
# Bundled Workflow Preset Helpers
# ---------------------------------------------------------------------------


def list_workflow_presets(*, presets_dir: pathlib.Path | str | None = None) -> list[str]:
    """Return sorted names of bundled workflow presets available on disk."""
    directory = pathlib.Path(presets_dir) if presets_dir is not None else PRESETS_DIR
    if not directory.is_dir():
        return []
    return sorted(
        path.stem
        for path in directory.glob("*.json")
        if path.is_file() and not path.name.startswith(".")
    )


def load_workflow_preset(
    name: str,
    *,
    presets_dir: pathlib.Path | str | None = None,
) -> WorkflowDefinition:
    """
    Load and validate a bundled workflow preset by name (e.g. `'minimal'`, `'dev-standard'`).

    Raises:
      - `WorkflowValidationError` for unsafe preset names or corrupt JSON.
      - `WorkflowNotFoundError` when no matching preset exists.
    """
    raw_name = str(name or "").strip()
    if raw_name.endswith(".json"):
        raw_name = raw_name[:-5]
    if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        raise WorkflowValidationError(f"Invalid workflow preset name: {name!r}.")

    directory = pathlib.Path(presets_dir) if presets_dir is not None else PRESETS_DIR
    preset_path = directory / f"{raw_name}.json"
    if not preset_path.is_file():
        available = list_workflow_presets(presets_dir=directory)
        avail_hint = ", ".join(available) if available else "none"
        raise WorkflowNotFoundError(
            f"Workflow preset {raw_name!r} not found. Available presets: {avail_hint}."
        )

    try:
        data = json.loads(preset_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowValidationError(
            f"Failed to parse workflow preset {preset_path.name}: {exc}"
        ) from exc

    if not isinstance(data, Mapping):
        raise WorkflowValidationError(
            f"Workflow preset {preset_path.name} must contain a JSON object."
        )

    workflow = WorkflowDefinition.from_dict(data)
    assert_valid_workflow(workflow)
    return workflow


# ---------------------------------------------------------------------------
# Internal Escaping & Formatting Helpers
# ---------------------------------------------------------------------------


def _coerce_workflow(workflow: WorkflowDefinition | Mapping[str, Any]) -> WorkflowDefinition:
    if isinstance(workflow, WorkflowDefinition):
        return workflow
    if isinstance(workflow, Mapping):
        return WorkflowDefinition.from_dict(workflow)
    raise WorkflowValidationError(
        f"Expected WorkflowDefinition or mapping, got {type(workflow).__name__}."
    )


def _coerce_item(item: WorkItem | Mapping[str, Any] | None) -> WorkItem | None:
    if item is None:
        return None
    if isinstance(item, WorkItem):
        return item
    if isinstance(item, Mapping):
        return WorkItem.from_dict(item)
    raise WorkflowValidationError(
        f"Expected WorkItem or mapping, got {type(item).__name__}."
    )


def _escape_mermaid_text(text: str) -> str:
    """Escape raw text for safe inclusion inside double-quoted Mermaid node/edge labels."""
    cleaned = str(text).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    cleaned = cleaned.replace("&", "&amp;")
    cleaned = cleaned.replace('"', "&quot;")
    cleaned = cleaned.replace("<", "&lt;")
    cleaned = cleaned.replace(">", "&gt;")
    return cleaned


def _escape_markdown_cell(text: str) -> str:
    """Escape text for safe inclusion inside a Markdown table cell."""
    cleaned = str(text).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return cleaned.replace("|", "\\|")


def _build_node_ids(workflow: WorkflowDefinition) -> tuple[dict[str, str], str]:
    """Build collision-free Mermaid node IDs for every stage plus a terminal node ID."""
    used: set[str] = set()
    stage_nodes: dict[str, str] = {}
    for stage in workflow.stages:
        base = "S_" + _NON_IDENT_RE.sub("_", stage.id)
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        stage_nodes[stage.id] = candidate

    terminal_id = "S_done"
    suffix = 2
    while terminal_id in used:
        terminal_id = f"S_done_{suffix}"
        suffix += 1
    return stage_nodes, terminal_id


def _resolve_stage_live_status(stage_id: str, item: WorkItem) -> str:
    """Map a work item's stage state onto one of the 5 visual Mermaid classes."""
    raw = str(item.stage_statuses.get(stage_id, "")).strip().lower()
    if raw == "done":
        return "done"
    if raw == "blocked":
        return "blocked"
    if raw in ("skipped", "grandfathered_skipped"):
        return "skipped"
    if raw == "active":
        if item.status == "blocked" and item.current_stage == stage_id:
            return "blocked"
        return "active"
    if raw == "pending":
        return "pending"

    if stage_id in item.completed_stages:
        return "done"
    if stage_id in item.skipped_stages:
        return "skipped"
    if stage_id == item.current_stage:
        return "blocked" if item.status == "blocked" else "active"
    return "pending"


def _resolve_terminal_live_status(item: WorkItem) -> str:
    if item.status == "completed" or item.current_stage in TERMINAL_STAGE_IDS:
        return "done"
    return "pending"


def _format_gate_brief(gate: WorkflowGate) -> str:
    if gate.type == "human_approval":
        return f"human_approval ({gate.mode})" if gate.mode else "human_approval"
    if gate.type in ("artifact_exists", "artifact_modified", "artifact_attested", "plan_exists"):
        if gate.artifact_uri:
            return f"{gate.type}: {gate.artifact_uri}"
        return gate.type
    if gate.type == "command" and gate.command:
        return f"command: {gate.command}"
    return gate.type


def _format_stage_label(index: int, stage: WorkflowStage) -> str:
    """Build a multi-line escaped Mermaid node label for a workflow stage."""
    title = f"{index}. {stage.name}"
    if stage.is_skippable:
        title += " [optional]"

    actor_meta = f"{stage.actor} · {stage.capability}" if stage.capability else stage.actor
    lines: list[str] = [_escape_mermaid_text(f"{title} ({actor_meta})")]

    if stage.required_artifacts:
        artifacts_summary = ", ".join(stage.required_artifacts)
        lines.append(_escape_mermaid_text(f"Artifacts: {artifacts_summary}"))

    if stage.gates:
        gates_summary = ", ".join(_format_gate_brief(g) for g in stage.gates)
        lines.append(_escape_mermaid_text(f"Gates: {gates_summary}"))

    if stage.verification:
        v_mode = stage.verification.get("mode")
        if v_mode:
            lines.append(_escape_mermaid_text(f"Verify: {v_mode}"))

    if stage.delivery:
        d_strategy = stage.delivery.get("strategy")
        if d_strategy:
            lines.append(_escape_mermaid_text(f"Deliver: {d_strategy}"))

    return "<br/>".join(lines)


def _format_mapping_summary(mapping: Mapping[str, Any]) -> str:
    """Render a compact single-cell summary of a verification or delivery config block."""
    if not mapping:
        return "—"
    parts: list[str] = []
    for key, value in mapping.items():
        if isinstance(value, (list, tuple)):
            rendered = ", ".join(str(v) for v in value)
            parts.append(f"{key}=[{rendered}]")
        elif isinstance(value, Mapping):
            nested = ", ".join(f"{k}:{v}" for k, v in value.items())
            parts.append(f"{key}={{{nested}}}")
        else:
            parts.append(f"{key}={value}")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Mermaid Compiler & Markdown Renderer
# ---------------------------------------------------------------------------


def compile_mermaid(
    workflow: WorkflowDefinition | Mapping[str, Any],
    *,
    item: WorkItem | Mapping[str, Any] | None = None,
    live: bool = False,
) -> str:
    """
    Compile a `WorkflowDefinition` into valid GitHub/VS Code Mermaid `flowchart TD`.

    When `live=True` and `item` is supplied, every node receives a live status class
    (`:::done`, `:::active`, `:::blocked`, `:::skipped`, `:::pending`) and matching
    `classDef` styling lines are emitted.
    """
    wf = _coerce_workflow(workflow)
    work_item = _coerce_item(item)
    use_live = bool(live and work_item is not None)

    node_ids, terminal_id = _build_node_ids(wf)
    has_terminal = any(
        (not st.next) or (st.next in TERMINAL_STAGE_IDS) for st in wf.stages
    )

    lines: list[str] = ["flowchart TD"]

    # Node declarations
    for idx, stage in enumerate(wf.stages, start=1):
        nid = node_ids[stage.id]
        label = _format_stage_label(idx, stage)
        class_suffix = ""
        if use_live and work_item is not None:
            status_cls = _resolve_stage_live_status(stage.id, work_item)
            class_suffix = f":::{status_cls}"
        lines.append(f'    {nid}["{label}"]{class_suffix}')

    if has_terminal:
        term_suffix = ""
        if use_live and work_item is not None:
            term_cls = _resolve_terminal_live_status(work_item)
            term_suffix = f":::{term_cls}"
        lines.append(f'    {terminal_id}(["Done"]){term_suffix}')

    # Edge declarations
    edge_lines: list[str] = []
    for stage in wf.stages:
        src = node_ids[stage.id]
        has_human_gate = any(g.type == "human_approval" for g in stage.gates)

        # Forward edge (`next` or implicit completion)
        if not stage.next or stage.next in TERMINAL_STAGE_IDS:
            dst = terminal_id
        elif stage.next in node_ids:
            dst = node_ids[stage.next]
        else:
            dst = ""

        if dst:
            if stage.on_reject:
                edge_label = "approved" if has_human_gate else "pass"
                edge_lines.append(
                    f'    {src} -->|"{_escape_mermaid_text(edge_label)}"| {dst}'
                )
            elif stage.is_skippable:
                edge_lines.append(f'    {src} -->|"pass / skip"| {dst}')
            else:
                edge_lines.append(f"    {src} --> {dst}")

        # Rejection dashed edge (`on_reject`)
        if stage.on_reject and stage.on_reject in node_ids:
            rej_dst = node_ids[stage.on_reject]
            edge_lines.append(f'    {src} -.->|"reject"| {rej_dst}')

    if edge_lines:
        lines.append("")
        lines.extend(edge_lines)

    # Live status class definitions
    if use_live:
        lines.append("")
        for cls_name in LIVE_STATUS_CLASSES:
            lines.append(f"    classDef {cls_name} {MERMAID_CLASS_DEFS[cls_name]}")

    return "\n".join(lines) + "\n"


def render_workflow_markdown(
    workflow: WorkflowDefinition | Mapping[str, Any],
    *,
    item: WorkItem | Mapping[str, Any] | None = None,
    live: bool = False,
) -> str:
    """
    Generate a complete `WORKFLOW.md` document for `workflow`, including:
      - Workflow metadata (and live work-item snapshot when `live=True` and `item` is supplied)
      - Embedded Mermaid `flowchart TD` block
      - Stage reference table (actor, artifacts, gates, verification, delivery, transitions)
      - Scope guard summary
    """
    wf = _coerce_workflow(workflow)
    work_item = _coerce_item(item)
    use_live = bool(live and work_item is not None)

    parts: list[str] = [f"# Workflow: `{wf.workflow_id}` (v{wf.version})", ""]

    if wf.description:
        parts.append(wf.description)
        parts.append("")

    applies_str = ", ".join(f"`{tag}`" for tag in wf.applies_to) if wf.applies_to else "—"
    parts.append(f"- **Schema Version:** `{wf.schema_version}`")
    parts.append(f"- **Applies To:** {applies_str}")
    parts.append(f"- **Stages:** {len(wf.stages)}")

    if use_live and work_item is not None:
        parts.append("")
        parts.append("## Live Work Item Status")
        parts.append("")
        parts.append(f"- **Item ID:** `{work_item.item_id}`")
        parts.append(f"- **Title:** {work_item.title}")
        parts.append(f"- **Status:** `{work_item.status}`")
        parts.append(f"- **Current Stage:** `{work_item.current_stage}`")
        parts.append(f"- **Workflow Version:** `v{work_item.workflow_version}`")

    parts.append("")
    parts.append("## Flowchart")
    parts.append("")
    mermaid_src = compile_mermaid(wf, item=work_item, live=use_live).rstrip("\n")
    parts.append("```mermaid")
    parts.append(mermaid_src)
    parts.append("```")

    if use_live:
        parts.append("")
        parts.append(
            "_Status legend: `done` (green), `active` (amber), `blocked` (red), "
            "`skipped` (indigo dashed), `pending` (gray)._"
        )

    parts.append("")
    parts.append("## Stages")
    parts.append("")

    headers = [
        "#",
        "Stage",
        "Actor",
        "Artifacts",
        "Gates",
        "Verification",
        "Delivery",
        "Transitions",
    ]
    if use_live:
        headers.append("Status")

    parts.append("| " + " | ".join(headers) + " |")
    parts.append("| " + " | ".join(":---" for _ in headers) + " |")

    for idx, stage in enumerate(wf.stages, start=1):
        stage_label = f"`{stage.id}` — {stage.name}"
        if stage.is_skippable:
            stage_label += " _(optional)_"

        actor_bits = [f"`{stage.actor}`"]
        if stage.capability:
            actor_bits.append(f"`{stage.capability}`")
        if stage.mode and stage.mode != "interactive":
            actor_bits.append(f"mode=`{stage.mode}`")
        actor_cell = ", ".join(actor_bits)

        artifacts_cell = (
            ", ".join(f"`{a}`" for a in stage.required_artifacts)
            if stage.required_artifacts
            else "—"
        )
        gates_cell = (
            "; ".join(_format_gate_brief(g) for g in stage.gates)
            if stage.gates
            else "—"
        )
        verify_cell = _format_mapping_summary(stage.verification)
        delivery_cell = _format_mapping_summary(stage.delivery)

        trans_bits = [f"next → `{stage.next or 'done'}`"]
        if stage.on_reject:
            trans_bits.append(f"reject → `{stage.on_reject}`")
        transitions_cell = "; ".join(trans_bits)

        row = [
            str(idx),
            _escape_markdown_cell(stage_label),
            _escape_markdown_cell(actor_cell),
            _escape_markdown_cell(artifacts_cell),
            _escape_markdown_cell(gates_cell),
            _escape_markdown_cell(verify_cell),
            _escape_markdown_cell(delivery_cell),
            _escape_markdown_cell(transitions_cell),
        ]
        if use_live and work_item is not None:
            row.append(f"`{_resolve_stage_live_status(stage.id, work_item)}`")
        parts.append("| " + " | ".join(row) + " |")

    parts.append("")
    parts.append("## Scope Guard")
    parts.append("")
    if wf.scope_guard is None:
        parts.append("No scope guard restrictions are configured for this workflow.")
    else:
        sg = wf.scope_guard
        if sg.description:
            parts.append(sg.description)
            parts.append("")
        parts.append(f"- **Policy:** `{sg.policy}`")
        if sg.promote_to:
            parts.append(f"- **Promote To:** `{sg.promote_to}`")
        if sg.forbid_categories:
            cats = ", ".join(f"`{c}`" for c in sg.forbid_categories)
            parts.append(f"- **Forbidden Categories:** {cats}")
        if sg.watched_paths:
            watched = ", ".join(f"`{p}`" for p in sg.watched_paths)
            parts.append(f"- **Watched Paths:** {watched}")

    parts.append("")
    return "\n".join(parts)


__all__ = [
    "LIVE_STATUS_CLASSES",
    "MERMAID_CLASS_DEFS",
    "PRESETS_DIR",
    "compile_mermaid",
    "list_workflow_presets",
    "load_workflow_preset",
    "render_workflow_markdown",
]
