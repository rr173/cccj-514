"""versioned_whoosh: a version-switchable document library over Whoosh.

See :mod:`versioned_whoosh.library` for the full documentation.  The main
entry point is :class:`versioned_whoosh.library.Library`.
"""

from versioned_whoosh.library import (
    AlreadyOpenError,
    ClosedError,
    CorruptionError,
    Hit,
    Library,
    LibraryError,
    NotInitializedError,
    Op,
    PHASE_BEGAN,
    PHASE_CAUGHT_UP,
    PHASE_CUTOVER,
    PHASE_REINDEXED,
    SearchResult,
    View,
)

__version__ = "1.0.0"

__all__ = [
    "Library",
    "View",
    "Op",
    "Hit",
    "SearchResult",
    "LibraryError",
    "NotInitializedError",
    "AlreadyOpenError",
    "ClosedError",
    "CorruptionError",
    "PHASE_BEGAN",
    "PHASE_REINDEXED",
    "PHASE_CAUGHT_UP",
    "PHASE_CUTOVER",
]
