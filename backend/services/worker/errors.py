"""Exception hierarchy for the persistent background job queue."""

from __future__ import annotations


class WorkerError(Exception):
    """Base exception for background queue operations."""


class InvalidJobTypeError(WorkerError):
    """Raised when an unknown `job_type` is requested."""


class DuplicateActiveJobError(WorkerError):
    """Raised when an active (`queued` or `running`) job already exists for the target."""

    def __init__(
        self,
        job_type: str,
        *,
        item_id: str | None = None,
        account_id: int | None = None,
    ) -> None:
        self.job_type = job_type
        self.item_id = item_id
        self.account_id = account_id
        target = f"item_id={item_id}" if item_id is not None else f"account_id={account_id}"
        super().__init__(f"Active job '{job_type}' already exists for {target}")


class JobNotFoundError(WorkerError):
    """Raised when a job ID does not exist."""


class JobNotCancellableError(WorkerError):
    """Raised when attempting to cancel a job that is already in a terminal state."""


class JobCancelledError(WorkerError):
    """Raised by a handler when it stops cleanly due to job cancellation."""
