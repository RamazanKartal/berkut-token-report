"""Find source files and say which folders could not be listed.

pathlib's `glob` and `rglob` skip such a folder without a word, so its usage would silently be missing.
Everything else is as they do it: hidden names count, links to folders are not entered, and the name
comparison follows the platform's rules.
"""

from __future__ import annotations

import os
from fnmatch import fnmatch
from pathlib import Path


def find(root: Path, pattern: str, *, recursive: bool = True) -> tuple[list[Path], list[Path]]:
    """(entries whose name matches, folders that exist but could not be listed). A missing root gives nothing."""
    found: list[Path] = []
    unreadable: list[Path] = []
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                children = [(Path(entry.path), entry.is_dir(follow_symlinks=False)) for entry in entries]
        except FileNotFoundError, NotADirectoryError:
            continue  # not there (any more): the collector handles files and roots that are gone
        except OSError:
            unreadable.append(folder)
            continue
        found.extend(path for path, _is_dir in children if fnmatch(path.name, pattern))
        if recursive:
            stack.extend(path for path, is_dir in children if is_dir)
    return found, unreadable
