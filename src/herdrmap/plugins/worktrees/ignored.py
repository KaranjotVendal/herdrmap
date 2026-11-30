from __future__ import annotations

from collections.abc import Iterable, Sequence
from fnmatch import fnmatchcase

# Ignored paths with a part matching one of these can be rebuilt and never hold a folder back;
# worktree_rebuildable adds more.
DEFAULT_REBUILDABLE = (
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "dist",
    "build",
    "target",
    ".next",
    ".turbo",
    ".parcel-cache",
    ".gradle",
    ".cache",
    "coverage",
    "htmlcov",
    ".coverage",
    "*.egg-info",
    "*.pyc",
    ".DS_Store",
    "tmp",
    "temp",
    ".astro",
    ".terraform",
    "test-results",
    "playwright-report",
    ".svelte-kit",
    ".nuxt",
    ".angular",
    "out",
)


def is_rebuildable(path: str, patterns: Iterable[str]) -> bool:
    # Whether any part of the ignored path ("node_modules/", "src/app.pyc") matches a pattern
    # (a name or a simple fnmatch pattern), or the whole path does.
    trimmed = path.rstrip("/")
    parts = [part for part in trimmed.split("/") if part]
    return any(
        fnmatchcase(trimmed, pattern) or any(fnmatchcase(part, pattern) for part in parts)
        for pattern in patterns
    )


def precious_paths(ignored: Sequence[str], extra_rebuildable: Iterable[str] = ()) -> list[str]:
    # The ignored paths that are not rebuildable (.env, local databases, data folders), in
    # their order.
    patterns = [*DEFAULT_REBUILDABLE, *extra_rebuildable]
    return [path for path in ignored if not is_rebuildable(path, patterns)]
