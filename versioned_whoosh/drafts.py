"""Compatibility module for the "draft" vocabulary of revision drafts.

The implementation lives in :mod:`versioned_whoosh.revisions`; this module
re-exports it for callers that import ``versioned_whoosh.drafts``.
"""

from versioned_whoosh.revisions import (  # noqa: F401
    Draft,
    DraftAlreadyExistsError,
    DraftClosedError,
    DraftConflict,
    DraftError,
    DraftNotFoundError,
    DraftPublishResult,
    PublishResult,
    RevisionDraft,
    RevisionMixin,
)

__all__ = [
    "RevisionMixin",
    "RevisionDraft",
    "Draft",
    "PublishResult",
    "DraftPublishResult",
    "DraftConflict",
    "DraftError",
    "DraftNotFoundError",
    "DraftAlreadyExistsError",
    "DraftClosedError",
]
