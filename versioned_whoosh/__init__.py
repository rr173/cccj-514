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
    Credential,
    DispatchError,
    Document,
    EditOwnershipError,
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
    RequestConflictError,
    SearchResult,
    SubmissionResult,
    Subscription,
    UnknownCredentialError,
    UnknownManualError,
    View,
)

__version__ = "1.1.0"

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
    "Credential",
    "SubmissionResult",
    "LibraryError",
    "NotInitializedError",
    "AlreadyOpenError",
    "ClosedError",
    "CorruptionError",
    "DispatchError",
    "UnknownManualError",
    "UnknownCredentialError",
    "EditOwnershipError",
    "RequestConflictError",
    "PHASE_BEGAN",
    "PHASE_REINDEXED",
    "PHASE_CAUGHT_UP",
    "PHASE_CUTOVER",
]
