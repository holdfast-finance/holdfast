"""Transfer review and edit schemas (PHASE-4 contract 5.1 and 5.3)."""

from __future__ import annotations

import uuid
from typing import Literal

from app.schemas.common import Model
from app.schemas.ledger import TransactionOut

TransferReason = Literal[
    "no_hint",
    "one_sided_hint",
    "refund_candidate",
    "user_treated_as_spending",
    "ambiguous",
    "likely",
]


class TransferUnmarkIn(Model):
    # True writes a "never a transfer" rejection for the leg instead of one for the pair.
    never: bool = False


class TransactionUnmarkOut(Model):
    legs: list[TransactionOut]


class TransferPairIn(Model):
    outflow_id: uuid.UUID
    inflow_id: uuid.UUID


class TransferPairOut(Model):
    group_id: uuid.UUID
    legs: list[TransactionOut]


class TransferEdgeOut(Model):
    suggestion_id: uuid.UUID
    outflow_id: uuid.UUID
    inflow_id: uuid.UUID
    reason: TransferReason
    days_apart: int
    can_pair: bool
    can_mark_legs: bool


class TransferGroupOut(Model):
    key: str
    legs: list[TransactionOut]
    edges: list[TransferEdgeOut]


class TransferOfferOut(Model):
    offer_id: uuid.UUID
    leg: TransactionOut  # the reader's own leg only


class TransferReviewPage(Model):
    groups: list[TransferGroupOut]
    offers: list[TransferOfferOut]
    next_cursor: str | None


class TransferAcceptOut(Model):
    result: Literal["paired", "linked"]
    legs: list[TransactionOut]


class TransferRejectIn(Model):
    scope: Literal["pair", "legs"] = "pair"
