"""The ledger refresh and review status for the caller."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from app.schemas.common import Model


class RefreshStatusOut(Model):
    status: Literal["queued", "running", "retrying", "succeeded", "failed"]
    finished_at: datetime | None


class LedgerStatusOut(Model):
    refresh: RefreshStatusOut | None
    transfer_review_count: int
    # C5d supplies the count once recurring series are stored.
    recurring_count: int


class RefreshOut(Model):
    run_id: uuid.UUID
    status: str
    created: bool
