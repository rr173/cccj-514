"""Compatibility module for :mod:`versioned_whoosh.revisions`.

The feature lives in :mod:`versioned_whoosh.revisions`; this module exists
so callers that imported the singular name ``versioned_whoosh.revision``
keep working.
"""

from versioned_whoosh.revisions import (  # noqa: F401
    DRAFTS_DIRNAME,
    KIND_COMMITTED,
    KIND_CONFLICT,
    KIND_NO_CHANGE,
    STATUS_EDITING,
    STATUS_PUBLISHED,
    Draft,
    DraftAlreadyExistsError,
    DraftClosedError,
    DraftConflict,
    DraftError,
    DraftNotFoundError,
    DraftPublishResult,
    PublishResult,
    Revision,
    RevisionAlreadyExistsError,
    RevisionConflict,
    RevisionDraft,
    RevisionError,
    RevisionMixin,
    RevisionNotFoundError,
    RevisionPublishResult,
    RevisionResult,
)

__all__ = [
    "RevisionMixin",
    "RevisionDraft",
    "Revision",
    "Draft",
    "PublishResult",
    "RevisionPublishResult",
    "DraftPublishResult",
    "RevisionResult",
    "RevisionConflict",
    "DraftConflict",
    "RevisionError",
    "RevisionNotFoundError",
    "RevisionAlreadyExistsError",
    "RevisionClosedError",
    "DraftError",
    "DraftNotFoundError",
    "DraftAlreadyExistsError",
    "DraftClosedError",
    "DRAFTS_DIRNAME",
    "STATUS_EDITING",
    "STATUS_PUBLISHED",
    "KIND_COMMITTED",
    "KIND_NO_CHANGE",
    "KIND_CONFLICT",
]
