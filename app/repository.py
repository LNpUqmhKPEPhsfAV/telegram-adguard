"""Backward-compatible import facade for the SQLite repository.

New code should import :class:`Database` from :mod:`app.storage`.
"""

from .storage import Database
from .storage.base import CLAIM_TTL_SECONDS, LOG_COLUMNS, LOG_UPDATE_COLUMNS, METRIC_FIELDS

__all__ = ["CLAIM_TTL_SECONDS", "Database", "LOG_COLUMNS", "LOG_UPDATE_COLUMNS", "METRIC_FIELDS"]
