"""Workspace file tree API — depth-limited directory listing.

Provides a nested tree structure for a given workspace path.
Used by the web frontend sidebar and system prompt injection.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Directories to always skip
_IGNORE_DIRS = frozenset({
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".next", ".nuxt", "dist", ".vite",
})

# Files to always skip
_IGNORE_FILES = frozenset({
    ".DS_Store", "Thumbs.db", ".gitkeep",
})


def _workspace_path(root: Path, rel: str) -> Path | None:
    # Paths from the browser are workspace-relative. Do not traverse symlinks,
    # including a link in a parent directory of a directly requested path.
    path = Path(rel)
    if path.anchor or '..' in path.parts or '\x00' in rel:
        return None
    target = root
    try:
        for part in path.parts:
            target /= part
            if target.is_symlink() or getattr(target, 'is_junction', lambda: False)():
                return None
        target.resolve().relative_to(root)
    except (ValueError, RuntimeError, OSError):
        return None
    return target


def _entries(folder: Path):
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _IGNORE_DIRS and not getattr(entry, 'is_junction', lambda: False)():
                        yield entry, True
                elif entry.name not in _IGNORE_FILES and entry.is_file(follow_symlinks=False):
                    yield entry, False
            except OSError:
                continue  # An entry can disappear while the directory is being listed.


def _directory(folder: Path, rel: str, depth: int) -> dict[str, Any]:
    children: list[dict[str, Any]] = []
    node = {"name": folder.name or str(folder), "path": rel or ".", "type": "directory",
            "truncated": depth == 0, "children": children}
    if depth == 0:
        return node  # A collapsed folder must not even be opened for counts.
    try:
        entries = sorted(_entries(folder), key=lambda item: (not item[1], item[0].name.lower()))
    except OSError:
        return {"name": folder.name, "path": rel or ".", "type": "error", "error": "cannot read directory"}
    for entry, is_dir in entries:
        child = f"{rel}/{entry.name}" if rel else entry.name
        if is_dir:
            children.append(_directory(Path(entry.path), child, depth - 1))
        else:
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            children.append({"name": entry.name, "path": child, "type": "file", "size": size})
    return node


def existing_files(root: Path, paths: tuple[str, ...]) -> list[str]:
    """Check literal message references without enumerating any directory."""
    found = []
    for rel in paths:
        path = Path(rel)
        if path.name in _IGNORE_FILES or _IGNORE_DIRS.intersection(path.parts[:-1]):
            continue
        target = _workspace_path(root, rel)
        if target and target.is_file():
            found.append(rel)
    return found


def complete_files(root: Path, query: str) -> list[str]:
    """Return only the first page of @ matches, without stat'ing every file."""
    needle = query.casefold()
    matches: list[str] = []
    pending = [(root, '', 1)]
    while pending:
        folder, prefix, depth = pending.pop()
        directories = []
        try:
            for entry, is_dir in _entries(folder):
                rel = prefix + entry.name
                if is_dir:
                    if depth < 8:
                        directories.append((Path(entry.path), rel + '/', depth + 1))
                elif needle in rel.casefold():
                    matches.append(rel)
                    if len(matches) == 12:
                        return matches
        except OSError:
            continue
        pending.extend(reversed(directories))
    return matches


def build_workspace_tree(
    workspace_path: Path,
    *,
    sub_path: str = "",
    max_depth: int = 2,
) -> dict[str, Any]:
    """Build a workspace file tree starting from workspace_path/sub_path.

    Args:
        workspace_path: Absolute path to the workspace root.
        sub_path: Optional subdirectory within the workspace to start from.
        max_depth: How many levels deep to recurse (1 = immediate children only).

    Returns:
        A depth of one reads only this directory, never the contents of child directories.
    """
    root = workspace_path.resolve()
    if sub_path:
        target = _workspace_path(root, sub_path)
        if target is None:
            return {
                "name": sub_path,
                "path": sub_path,
                "type": "error",
                "error": "path traversal not allowed",
            }
        if not target.exists():
            return {
                "name": sub_path,
                "path": sub_path,
                "type": "error",
                "error": "path not found",
            }
        rel = target.relative_to(root).as_posix()
    else:
        target = root
        rel = ""

    if target.is_file():
        return {"name": target.name, "path": rel, "type": "file", "size": target.stat().st_size}
    return _directory(target, '' if rel == '.' else rel, max_depth)
