"""Deterministic classification of workspace product changes."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Iterable, Tuple


class ProductArtifactFilter:
    """Exclude universally generated Python runtime artifacts from product work."""

    EXCLUDED_DIRECTORY_NAMES = frozenset({"__pycache__"})
    EXCLUDED_SUFFIXES = (".pyc", ".pyo")

    def is_product_path(self, value: str) -> bool:
        if not isinstance(value, str) or not value or "\x00" in value:
            return False
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            return False
        if any(part in self.EXCLUDED_DIRECTORY_NAMES for part in path.parts):
            return False
        return not path.name.endswith(self.EXCLUDED_SUFFIXES)

    def filter_paths(self, values: Iterable[str]) -> Tuple[str, ...]:
        return tuple(sorted({value for value in values if self.is_product_path(value)}))

    @property
    def git_exclusion_pathspecs(self) -> Tuple[str, ...]:
        """Defense-in-depth pathspecs; Python classification remains authoritative."""
        return (
            ":(exclude,glob)**/__pycache__/**",
            ":(exclude,glob)**/*.pyc",
            ":(exclude,glob)**/*.pyo",
        )
