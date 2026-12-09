"""versioned_whoosh: a version-switchable document library over Whoosh.

See :mod:`versioned_whoosh.library` for the full documentation.  The main
entry point is :class:`versioned_whoosh.library.Library`.
"""

from versioned_whoosh.library import (
    AlreadyOpenError,
    Batch,
    Change,
    ClosedError,
    CorruptionError,
    Document,
    Hit,
    InitialListing,
    Library,
    LibraryError,
    NotInitializedError,
    Op,
    PHASE_BEGAN,
    PHASE_CAUGHT_UP,
    PHASE_CUTOVER,
    PHASE_REINDEXED,
    SearchResult,
    Subscription,
    View,
)

__version__ = "1.0.0"

__all__ = [
    "Library",
    "View",
    "Subscription",
    "Op",
    "Hit",
    "SearchResult",
    "InitialListing",
    "Document",
    "Change",
    "Batch",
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
