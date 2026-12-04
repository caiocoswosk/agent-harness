"""
Segment-accurate glob matching, exact wildcard overlap detection, and
POSIX umask-respecting atomic file I/O.

Key guarantees:
  - `*`, `?`, and `[...]` NEVER match `/` (eliminates cross-directory false positives).
  - `**` as a standalone path segment matches zero or more path segments.
  - `paths_overlap(a, b)` performs exact segment- and token-level NFA intersection
    so overlapping globs (e.g. `src/*.ts` vs `src/app.*`) never produce false negatives
    and disjoint globs (e.g. `src/*.ts` vs `src/sub/*.ts` or `src/*.py`) never produce
    false positives.
  - `atomic_write_text` / `atomic_write_bytes` / `atomic_write_json` preserve existing
    file permissions or apply the current POSIX umask to `default_mode` (0o644),
    eliminating `tempfile.mkstemp`'s `0600` permission leakage.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import pathlib
import re
import stat
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Sequence


_UMASK_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Path & Glob Normalization
# ---------------------------------------------------------------------------


def normalize_pattern(pattern: str) -> str:
    """Normalize a relative POSIX path or glob pattern."""
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def is_glob(pattern: str) -> bool:
    """Return True if the pattern contains any glob metacharacters."""
    return any(ch in pattern for ch in ("*", "?", "["))


def glob_base_prefix(pattern: str) -> str:
    """Return the longest leading literal directory prefix before any glob segment."""
    norm = normalize_pattern(pattern)
    if not norm:
        return ""
    prefix: list[str] = []
    for seg in norm.split("/"):
        if is_glob(seg):
            break
        prefix.append(seg)
    return "/".join(prefix)


def _split_segments(norm_pattern: str) -> tuple[str, ...]:
    """Split a normalized pattern into segments, collapsing consecutive `**`."""
    raw = norm_pattern.split("/")
    collapsed: list[str] = []
    for seg in raw:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    return tuple(collapsed)


# ---------------------------------------------------------------------------
# Single-Segment Tokenizer, Matcher & Exact Overlap
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    kind: str  # "STAR", "ANY", "CHAR", "CLASS"
    char: str = ""
    chars: frozenset[str] = frozenset()
    negated: bool = False


@functools.lru_cache(maxsize=2048)
def _tokenize_segment(seg: str) -> tuple[_Token, ...]:
    """Parse a single path-segment glob (no `/`) into normalized tokens."""
    tokens: list[_Token] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1].kind != "STAR":
                tokens.append(_Token("STAR"))
            i += 1
        elif ch == "?":
            tokens.append(_Token("ANY"))
            i += 1
        elif ch == "[":
            parsed = _parse_char_class(seg, i)
            if parsed is None:
                tokens.append(_Token("CHAR", char="["))
                i += 1
            else:
                token, next_i = parsed
                tokens.append(token)
                i = next_i
        else:
            tokens.append(_Token("CHAR", char=ch))
            i += 1
    return tuple(tokens)


def _parse_char_class(seg: str, start: int) -> tuple[_Token, int] | None:
    """Parse `[...]` starting at `start`. Returns None if no closing `]` exists."""
    n = len(seg)
    j = start + 1
    if j >= n:
        return None
    negated = False
    if seg[j] in ("!", "^"):
        negated = True
        j += 1
    if j >= n:
        return None

    chars: set[str] = set()
    first = True
    while j < n:
        if seg[j] == "]" and not first:
            chars.discard("/")
            return _Token("CLASS", chars=frozenset(chars), negated=negated), j + 1
        first = False
        if j + 2 < n and seg[j + 1] == "-" and seg[j + 2] != "]":
            lo, hi = ord(seg[j]), ord(seg[j + 2])
            if lo <= hi:
                for code in range(lo, hi + 1):
                    c = chr(code)
                    if c != "/":
                        chars.add(c)
            j += 3
        else:
            if seg[j] != "/":
                chars.add(seg[j])
            j += 1
    return None


@functools.lru_cache(maxsize=2048)
def _compile_segment_regex(pat_seg: str) -> re.Pattern[str]:
    """Compile a single path-segment glob into an exact anchored regex."""
    tokens = _tokenize_segment(pat_seg)
    parts: list[str] = ["^"]
    for tok in tokens:
        if tok.kind == "STAR":
            parts.append("[^/]*")
        elif tok.kind == "ANY":
            parts.append("[^/]")
        elif tok.kind == "CHAR":
            parts.append(re.escape(tok.char))
        elif tok.kind == "CLASS":
            escaped = "".join(re.escape(c) for c in sorted(tok.chars))
            if tok.negated:
                parts.append(f"[^/{escaped}]")
            elif not escaped:
                # Impossible class (e.g. `[/]`) never matches any segment character.
                parts.append("(?!)")
            else:
                parts.append(f"[{escaped}]")
    parts.append("$")
    return re.compile("".join(parts))


def segment_matches(segment: str, pattern_segment: str) -> bool:
    """Return True iff concrete single path segment matches `pattern_segment`."""
    if "/" in segment or not segment:
        return False
    if not is_glob(pattern_segment):
        return segment == pattern_segment
    return _compile_segment_regex(pattern_segment).match(segment) is not None


def _atoms_intersect(a: _Token, b: _Token) -> bool:
    """Return True iff two single-character atoms share at least one valid non-`/` char."""
    if a.kind == "CLASS" and not a.negated and not a.chars:
        return False
    if b.kind == "CLASS" and not b.negated and not b.chars:
        return False

    if a.kind == "ANY" or b.kind == "ANY":
        other = b if a.kind == "ANY" else a
        if other.kind == "CHAR":
            return other.char != "/"
        return True

    if a.kind == "CHAR" and b.kind == "CHAR":
        return a.char == b.char and a.char != "/"

    if a.kind == "CHAR" and b.kind == "CLASS":
        return a.char != "/" and ((a.char in b.chars) != b.negated)
    if b.kind == "CHAR" and a.kind == "CLASS":
        return b.char != "/" and ((b.char in a.chars) != a.negated)

    # Both are CLASS
    if not a.negated and not b.negated:
        return bool(a.chars & b.chars)
    if a.negated and not b.negated:
        return bool(b.chars - a.chars)
    if not a.negated and b.negated:
        return bool(a.chars - b.chars)
    # Two negated finite sets always intersect over the unbounded non-'/' alphabet.
    return True


@functools.lru_cache(maxsize=4096)
def segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Return True iff there exists a non-empty segment string matching both globs."""
    if not seg_a or not seg_b:
        return False
    if not is_glob(seg_a) and not is_glob(seg_b):
        return seg_a == seg_b
    if not is_glob(seg_a):
        return segment_matches(seg_a, seg_b)
    if not is_glob(seg_b):
        return segment_matches(seg_b, seg_a)

    ta = _tokenize_segment(seg_a)
    tb = _tokenize_segment(seg_b)
    m, n = len(ta), len(tb)

    @functools.lru_cache(maxsize=None)
    def dp(i: int, j: int, non_empty: bool) -> bool:
        if i == m and j == n:
            return non_empty

        a_star = i < m and ta[i].kind == "STAR"
        b_star = j < n and tb[j].kind == "STAR"

        if a_star and b_star:
            # Either star finishes, or both jointly emit >=1 arbitrary char.
            if dp(i + 1, j, non_empty) or dp(i, j + 1, non_empty):
                return True
            if not non_empty:
                return dp(i + 1, j, True) or dp(i, j + 1, True)
            return False

        if a_star:
            # A's star matches 0 chars, or consumes B's current 1-char atom.
            if dp(i + 1, j, non_empty):
                return True
            if j < n and _atoms_intersect(_Token("ANY"), tb[j]):
                return dp(i, j + 1, True)
            return False

        if b_star:
            # B's star matches 0 chars, or consumes A's current 1-char atom.
            if dp(i, j + 1, non_empty):
                return True
            if i < m and _atoms_intersect(ta[i], _Token("ANY")):
                return dp(i + 1, j, True)
            return False

        if i < m and j < n and _atoms_intersect(ta[i], tb[j]):
            return dp(i + 1, j + 1, True)
        return False

    return dp(0, 0, False)


# ---------------------------------------------------------------------------
# Multi-Segment Path Matching & Overlap Detection
# ---------------------------------------------------------------------------


def path_matches_pattern(rel_path: str, pattern: str) -> bool:
    """
    Return True iff concrete relative path `rel_path` matches glob/path `pattern`.

    - Non-glob patterns match either the exact path or any descendant under it
      (`src/utils` matches `src/utils` and `src/utils/a.ts`, never `src/utils2/a.ts`).
    - `*`, `?`, `[...]` match strictly within a single path segment (never across `/`).
    - `**` as a standalone segment matches zero or more path segments.
    """
    rel = normalize_pattern(rel_path)
    pat = normalize_pattern(pattern)
    if not rel or not pat:
        return False
    if rel == pat:
        return True
    if not is_glob(pat):
        return rel.startswith(pat + "/")

    rel_segs = rel.split("/")
    pat_segs = _split_segments(pat)
    pn, rn = len(pat_segs), len(rel_segs)

    @functools.lru_cache(maxsize=None)
    def match(pi: int, ri: int) -> bool:
        if pi == pn:
            return ri == rn
        if pat_segs[pi] == "**":
            # Match zero segments or consume one path segment.
            if match(pi + 1, ri):
                return True
            if ri < rn:
                return match(pi, ri + 1)
            return False
        if ri < rn and segment_matches(rel_segs[ri], pat_segs[pi]):
            return match(pi + 1, ri + 1)
        return False

    return match(0, 0)


@functools.lru_cache(maxsize=4096)
def _segment_lists_overlap(segs_a: tuple[str, ...], segs_b: tuple[str, ...]) -> bool:
    """Exact DP intersection of two normalized segment patterns (supporting `**`)."""
    m, n = len(segs_a), len(segs_b)

    @functools.lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == m and j == n:
            return True

        a_rec = i < m and segs_a[i] == "**"
        b_rec = j < n and segs_b[j] == "**"

        if a_rec and b_rec:
            return dp(i + 1, j) or dp(i, j + 1)

        if a_rec:
            # `**` matches 0 segments, or consumes 1 segment from B.
            if dp(i + 1, j):
                return True
            if j < n:
                return dp(i, j + 1)
            return False

        if b_rec:
            if dp(i, j + 1):
                return True
            if i < m:
                return dp(i + 1, j)
            return False

        if i < m and j < n and segments_overlap(segs_a[i], segs_b[j]):
            return dp(i + 1, j + 1)
        return False

    return dp(0, 0)


def paths_overlap(pattern_a: str, pattern_b: str) -> bool:
    """
    Return True iff the sets of concrete paths matched by `pattern_a` and `pattern_b`
    have a non-empty intersection.
    """
    na = normalize_pattern(pattern_a)
    nb = normalize_pattern(pattern_b)
    if not na or not nb:
        return False
    if na == nb:
        return True

    # Non-glob directory prefix containment (e.g. `src/components` vs `src/components/*.tsx`).
    if not is_glob(na) and nb.startswith(na + "/"):
        return True
    if not is_glob(nb) and na.startswith(nb + "/"):
        return True

    return _segment_lists_overlap(_split_segments(na), _split_segments(nb))


def owned_sets_overlap(
    paths_a: Iterable[str],
    paths_b: Iterable[str],
) -> list[tuple[str, str]]:
    """Return all conflicting `(pattern_a, pattern_b)` pairs whose path sets intersect."""
    list_b = list(paths_b)
    conflicts: list[tuple[str, str]] = []
    for pa in paths_a:
        for pb in list_b:
            if paths_overlap(pa, pb):
                conflicts.append((pa, pb))
    return conflicts


def path_matches_any(rel_path: str, patterns: Sequence[str] | Iterable[str]) -> bool:
    """Return True iff `rel_path` matches at least one pattern in `patterns`."""
    return any(path_matches_pattern(rel_path, pat) for pat in patterns)


# ---------------------------------------------------------------------------
# POSIX Umask-Respecting Atomic File I/O
# ---------------------------------------------------------------------------


def current_umask() -> int:
    """
    Return the process POSIX umask safely.

    Reads `/proc/self/status` on Linux to avoid mutating process-wide umask state;
    falls back to a lock-protected `os.umask` probe on other POSIX platforms.
    """
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass

    with _UMASK_LOCK:
        mask = os.umask(0o022)
        os.umask(mask)
        return mask


def _resolve_target_mode(
    path: pathlib.Path,
    *,
    mode: int | None,
    default_mode: int,
) -> int:
    """Determine final POSIX permission bits for an atomic write."""
    if mode is not None:
        return mode & 0o7777
    try:
        st = os.stat(path)
        return stat.S_IMODE(st.st_mode)
    except FileNotFoundError:
        return (default_mode & 0o777) & ~current_umask()


def atomic_write_bytes(
    path: pathlib.Path | str,
    data: bytes,
    *,
    mode: int | None = None,
    default_mode: int = 0o644,
) -> None:
    """
    Atomically write bytes to `path` via temp file + fsync + `os.replace`.

    Preserves existing file permissions when overwriting, or applies the active
    POSIX umask to `default_mode` (0o644) for new files. Pass `mode=0o600` to
    explicitly restrict permissions (e.g. secret keys).
    """
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target_mode = _resolve_target_mode(target, mode=mode, default_mode=default_mode)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), target_mode)
        os.replace(tmp_name, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(
    path: pathlib.Path | str,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    default_mode: int = 0o644,
) -> None:
    """Atomically write UTF-8 text while preserving POSIX umask / existing file mode."""
    atomic_write_bytes(
        path,
        content.encode(encoding),
        mode=mode,
        default_mode=default_mode,
    )


def atomic_write_json(
    path: pathlib.Path | str,
    data: Any,
    *,
    mode: int | None = None,
    default_mode: int = 0o644,
) -> None:
    """Atomically write pretty-printed JSON while preserving POSIX umask / existing mode."""
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload, mode=mode, default_mode=default_mode)
