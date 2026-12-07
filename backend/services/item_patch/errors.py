"""Domain exceptions for item field-level `PATCH`, worker merge, and soft delete."""

from __future__ import annotations

from collections.abc import Sequence

from backend.services.item_patch.types import ConflictReason


class ItemServiceError(Exception):
    """Base domain error for item mutation operations."""


class ItemNotFoundError(ItemServiceError):
    """Raised when the requested `item_id` does not exist."""

    def __init__(self, item_id: str) -> None:
        super().__init__(f"Item '{item_id}' not found")
        self.item_id = item_id


class ItemDeletedError(ItemServiceError):
    """Raised when attempting to mutate a soft-deleted item in Trash."""

    def __init__(self, item_id: str) -> None:
        super().__init__(f"Item '{item_id}' is soft-deleted (in Trash)")
        self.item_id = item_id


class InvalidPatchFieldError(ItemServiceError):
    """Raised when `dirty_fields` contains an unknown or read-only field."""

    def __init__(self, field_name: str) -> None:
        super().__init__(f"Field '{field_name}' cannot be patched")
        self.field_name = field_name


class PriceForbiddenForWorkerError(ItemServiceError):
    """Raised if any background worker attempts to write `price` (AGENTS.md invariant #4)."""


class ItemConflictError(ItemServiceError):
    """Raised on genuine HTTP 409 scenarios (same-field human conflict or active Ozon sync)."""

    def __init__(
        self,
        *,
        item_id: str,
        current_version: int,
        reason: ConflictReason,
        base_version: int | None = None,
        conflicting_fields: Sequence[str] = (),
    ) -> None:
        fields_part = f" fields={list(conflicting_fields)}" if conflicting_fields else ""
        super().__init__(
            f"Conflict on item '{item_id}' (reason={reason}, "
            f"base_version={base_version}, current_version={current_version}{fields_part})"
        )
        self.item_id = item_id
        self.base_version = base_version
        self.current_version = current_version
        self.reason = reason
        self.conflicting_fields = list(conflicting_fields)
