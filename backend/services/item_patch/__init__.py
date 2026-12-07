"""Field-level `PATCH`, background worker merge, soft delete, and `review_confirmed` guard.

Implements ARCHITECTURE.md §3.1, §5.3–5.4, §6.4, ADR-006/007/012/016, and AGENTS.md
invariants #3, #4, #5, #6, #7, #8, #10, #11, #12, #13:
- Atomic write serialization via `lock_for_write` (`BEGIN IMMEDIATE` on SQLite /
  `SELECT ... FOR UPDATE` on PostgreSQL).
- Zero false `409 Conflict` when `version` grew due to background workers (`recognize_item`,
  `ozon_poll_task`, etc.) or disjoint human field edits; `409` is raised ONLY on same-field
  human-vs-human collision (`human_version > base_version` with a different value) or while
  an Ozon upload/restore is actively in flight.
- Unconditional priority of `manual_locks_json` over background workers; clearing a field
  (`None`, `""`, `[]`, `{}`) or passing `unlock_fields` removes its manual lock.
- Hard code-level prohibition against AI/worker writing `price` (and physical dimensions/weight).
- Atomic `expected_photos_hash` check inside the worker's write transaction against stale AI results.
- Automatic reset of `review_confirmed = False` whenever any edit or worker update introduces
  or re-triggers a yellow warning (using DB-stored `CategoryProfile` / `OzonAccount` rules,
  with zero hardcoded business constants).
- Soft delete (`deleted_at`) with Trash restore, active `recognize_item` cancellation, and
  strict preservation of burned `offer_id` / `sku_allocations`.
"""

from backend.services.item_patch.errors import (
    InvalidPatchFieldError,
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    ItemServiceError,
    PriceForbiddenForWorkerError,
)
from backend.services.item_patch.lifecycle import (
    restore_deleted_item,
    soft_delete_item,
)
from backend.services.item_patch.merge import (
    apply_worker_fields,
    patch_item,
)
from backend.services.item_patch.storage import apply_soft_delete_filter
from backend.services.item_patch.types import (
    ACTIVE_JOB_STATUSES,
    AI_PHYSICAL_PROTECTED_FIELDS,
    ALL_DIRECT_EDITABLE_FIELDS,
    BOOK_DETAILS_EDITABLE_FIELDS,
    ITEM_EDITABLE_FIELDS,
    NON_LOCKABLE_CONTROL_FIELDS,
    NULLABLE_STRING_FIELDS,
    OZON_BLOCKING_JOB_TYPES,
    ConflictReason,
    PatchResult,
    WorkerDiscardReason,
    WorkerMergeResult,
)
from backend.services.item_patch.validation import (
    calculate_old_price,
    compute_photos_hash,
    reevaluate_item_soft_validations,
)

__all__ = [
    "ACTIVE_JOB_STATUSES",
    "AI_PHYSICAL_PROTECTED_FIELDS",
    "ALL_DIRECT_EDITABLE_FIELDS",
    "BOOK_DETAILS_EDITABLE_FIELDS",
    "ITEM_EDITABLE_FIELDS",
    "NON_LOCKABLE_CONTROL_FIELDS",
    "NULLABLE_STRING_FIELDS",
    "OZON_BLOCKING_JOB_TYPES",
    "ConflictReason",
    "InvalidPatchFieldError",
    "ItemConflictError",
    "ItemDeletedError",
    "ItemNotFoundError",
    "ItemServiceError",
    "PatchResult",
    "PriceForbiddenForWorkerError",
    "WorkerDiscardReason",
    "WorkerMergeResult",
    "apply_soft_delete_filter",
    "apply_worker_fields",
    "calculate_old_price",
    "compute_photos_hash",
    "patch_item",
    "reevaluate_item_soft_validations",
    "restore_deleted_item",
    "soft_delete_item",
]
