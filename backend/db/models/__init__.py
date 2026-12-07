"""SQLAlchemy 2.0 ORM models package facade (ARCHITECTURE.md v1.1).

Importing this package eagerly loads all 4 database contours so that every table
is registered on `Base.metadata` (required by Alembic autogenerate).
"""

from __future__ import annotations

from backend.db.models.base import (
    ALLOCATION_REASONS,
    ISBN_SOURCES,
    JOB_STATUSES,
    JOB_TYPES,
    NAMING_CONVENTION,
    OZON_STATUSES,
    PHOTO_ROLES,
    RESTORE_STAGES,
    STOCK_STATUSES,
    STORAGE_LOCATIONS,
    USER_ROLES,
    WORK_LOG_OPERATIONS,
    WORKFLOW_STATUSES,
    Base,
    UTCDateTime,
    generate_uuid_str,
    utcnow,
)
from backend.db.models.catalog import (
    Alias,
    CategoryProfile,
    OzonCategoryAttribute,
    OzonDictionaryCache,
    OzonDictionaryMiss,
)
from backend.db.models.core import (
    BookDetails,
    Item,
    ItemIsbn,
    ItemPhoto,
    ItemRawSnapshot,
    User,
)
from backend.db.models.ops import (
    ACTIVE_ACCOUNT_JOB_WHERE_SQL,
    ACTIVE_ITEM_JOB_WHERE_SQL,
    AiUsageLog,
    BackgroundJob,
    WorkLog,
)
from backend.db.models.ozon import (
    OzonAccount,
    OzonListing,
    SkuAllocation,
    SkuCounter,
    SkuHistory,
)

__all__ = [
    "ACTIVE_ACCOUNT_JOB_WHERE_SQL",
    "ACTIVE_ITEM_JOB_WHERE_SQL",
    "ALLOCATION_REASONS",
    "ISBN_SOURCES",
    "JOB_STATUSES",
    "JOB_TYPES",
    "NAMING_CONVENTION",
    "OZON_STATUSES",
    "PHOTO_ROLES",
    "RESTORE_STAGES",
    "STOCK_STATUSES",
    "STORAGE_LOCATIONS",
    "USER_ROLES",
    "WORKFLOW_STATUSES",
    "WORK_LOG_OPERATIONS",
    "AiUsageLog",
    "Alias",
    "BackgroundJob",
    "Base",
    "BookDetails",
    "CategoryProfile",
    "Item",
    "ItemIsbn",
    "ItemPhoto",
    "ItemRawSnapshot",
    "OzonAccount",
    "OzonCategoryAttribute",
    "OzonDictionaryCache",
    "OzonDictionaryMiss",
    "OzonListing",
    "SkuAllocation",
    "SkuCounter",
    "SkuHistory",
    "UTCDateTime",
    "User",
    "WorkLog",
    "generate_uuid_str",
    "utcnow",
]
