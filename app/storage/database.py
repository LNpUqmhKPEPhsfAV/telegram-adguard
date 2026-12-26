"""The public SQLite repository type, composed from domain mixins."""

from __future__ import annotations

from .admins import AdminsMixin
from .ai_config import AIConfigMixin
from .audit import AuditMixin
from .base import DatabaseCore
from .members import MembersMixin
from .metrics import MetricsMixin
from .moderation import ModerationMixin
from .pool import PoolMixin
from .rules import RulesMixin
from .settings import SettingsMixin
from .tickets import TicketMixin


class Database(
    DatabaseCore,
    SettingsMixin,
    AuditMixin,
    MembersMixin,
    PoolMixin,
    ModerationMixin,
    MetricsMixin,
    AdminsMixin,
    AIConfigMixin,
    RulesMixin,
    TicketMixin,
):
    """SQLite persistence, split into domain-specific collaborators."""

    pass
