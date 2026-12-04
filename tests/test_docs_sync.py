#!/usr/bin/env python3
"""
Living Documentation Synchronization Tests (`tests/test_docs_sync.py`).

Enforces zero documentation drift with Python 3.10+ stdlib only:
  1. Every top-level and nested subcommand registered in
     `agent_harness.cli.build_parser()` (plus `hook` sub-targets) is
     documented in `docs/reference/cli-reference.md`.
  2. Every relative Markdown link in `README.md` and `docs/**/*.md` resolves
     to an existing file on disk.
  3. Every fenced ```json block in `docs/reference/schemas.md` parses cleanly
     with `json.loads()` (at least 4 schema examples).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.cli import build_parser  # noqa: E402

DOCS_DIR = REPO_ROOT / "docs"
CLI_REF_PATH = DOCS_DIR / "reference" / "cli-reference.md"
SCHEMAS_PATH = DOCS_DIR / "reference" / "schemas.md"

_FENCED_BLOCK_RE = re.compile(r"(```|~~~)[^\n]*\n.*?\n\1", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"(?<!\!)\[[^\]]+\]\(([^)]+)\)")
_JSON_FENCE_RE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)

# Legacy v1 link in read-only docs/PROTOCOL.md pointing to a pre-v2 planning doc.
_KNOWN_LEGACY_DOC_LINKS: frozenset[tuple[str, str]] = frozenset(
    {("docs/PROTOCOL.md", "../docs/plans/phase-9-universal-harness.md")}
)


def _extract_subcommands(parser: argparse.ArgumentParser, prefix: str = "") -> list[str]:
    """Recursively collect every top-level and nested subcommand from an ArgumentParser."""
    commands: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                full_cmd = f"{prefix} {name}".strip()
                commands.append(full_cmd)
                commands.extend(_extract_subcommands(subparser, full_cmd))
    return commands


def _extract_hook_targets(parser: argparse.ArgumentParser) -> list[str]:
    """Extract positional choice targets of the `hook` subcommand."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            hook_parser = action.choices.get("hook")
            if hook_parser is not None:
                for sub_action in hook_parser._actions:
                    if sub_action.dest == "hook_name" and sub_action.choices:
                        return [str(choice) for choice in sub_action.choices]
    return []


def _strip_code_segments(markdown_text: str) -> str:
    """Remove fenced code blocks and inline code spans before scanning Markdown links."""
    without_fences = _FENCED_BLOCK_RE.sub("", markdown_text)
    return _INLINE_CODE_RE.sub("", without_fences)


class TestDocsSync(unittest.TestCase):
    def test_all_cli_subcommands_documented_in_cli_reference(self) -> None:
        self.assertTrue(CLI_REF_PATH.is_file(), f"Missing {CLI_REF_PATH}")
        cli_ref_text = CLI_REF_PATH.read_text(encoding="utf-8")

        parser = build_parser()
        subcommands = _extract_subcommands(parser)
        self.assertGreater(len(subcommands), 0, "Expected registered CLI subcommands")

        headings = {
            match.group(1).strip()
            for match in re.finditer(r"^#{2,6}\s+`([^`]+)`", cli_ref_text, re.MULTILINE)
        }

        missing: list[str] = []
        for cmd in subcommands:
            if cmd not in headings:
                missing.append(cmd)

        self.assertEqual(
            missing,
            [],
            f"CLI subcommands missing dedicated heading in docs/reference/cli-reference.md: {missing}",
        )

        # Also verify every `hook` sub-target choice is documented.
        for target in _extract_hook_targets(parser):
            self.assertIn(
                target,
                cli_ref_text,
                f"Hook target {target!r} missing from docs/reference/cli-reference.md",
            )

    def test_no_broken_relative_links_in_readme_and_docs(self) -> None:
        md_files = [REPO_ROOT / "README.md", *sorted(DOCS_DIR.rglob("*.md"))]
        broken: list[str] = []

        for md_path in md_files:
            self.assertTrue(md_path.is_file(), f"Expected Markdown file missing: {md_path}")
            rel_file = md_path.relative_to(REPO_ROOT).as_posix()
            stripped = _strip_code_segments(md_path.read_text(encoding="utf-8"))
            for match in _MD_LINK_RE.finditer(stripped):
                raw_target = match.group(1).strip()
                if not raw_target:
                    continue
                # Support optional Markdown link title: [text](path "title")
                target = raw_target.split()[0].strip("<>")
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                if (rel_file, target) in _KNOWN_LEGACY_DOC_LINKS:
                    continue
                path_part = target.split("#", 1)[0].split("?", 1)[0]
                if not path_part:
                    continue
                resolved = (
                    (REPO_ROOT / path_part.lstrip("/")).resolve()
                    if path_part.startswith("/")
                    else (md_path.parent / path_part).resolve()
                )
                if not resolved.exists():
                    broken.append(f"{rel_file} -> {raw_target} (resolved: {resolved})")

        self.assertEqual(broken, [], "Broken relative Markdown links found:\n" + "\n".join(broken))

    def test_schemas_json_blocks_are_valid(self) -> None:
        self.assertTrue(SCHEMAS_PATH.is_file(), f"Missing {SCHEMAS_PATH}")
        text = SCHEMAS_PATH.read_text(encoding="utf-8")
        blocks = _JSON_FENCE_RE.findall(text)
        self.assertGreaterEqual(
            len(blocks),
            4,
            f"Expected at least 4 ```json schema blocks in {SCHEMAS_PATH}, found {len(blocks)}",
        )

        for idx, raw_block in enumerate(blocks, start=1):
            try:
                parsed = json.loads(raw_block)
            except json.JSONDecodeError as exc:
                self.fail(f"Invalid JSON in schemas.md block #{idx}: {exc}\n{raw_block}")
            self.assertIsInstance(
                parsed,
                dict,
                f"Expected JSON object in schemas.md block #{idx}, got {type(parsed).__name__}",
            )


if __name__ == "__main__":
    unittest.main()
