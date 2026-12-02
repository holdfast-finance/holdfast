"""Account ownership and visibility changes."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.schemas.common import Model
from app.schemas.ledger import AccountVisibility


class AccountOwnershipIn(Model):
    owner: Literal["me", "joint"] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    visibility: AccountVisibility | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @model_validator(mode="after")
    def require_change(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Set an owner or a visibility.")
        if ("owner" in self.model_fields_set and self.owner is None) or (
            "visibility" in self.model_fields_set and self.visibility is None
        ):
            raise ValueError("Owner and visibility can't be null.")
        return self
