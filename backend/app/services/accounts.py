"""Change account ownership and visibility in the caller's person-scoped session."""

from __future__ import annotations

import uuid

from sqlalchemy import or_, select

from app.db_context import scoped_session
from app.models import Account, Document, ImportRun, Transaction
from app.schemas.accounts import AccountOwnershipIn
from app.schemas.ledger import AccountOut
from app.services import audit
from app.services.context import RequestContext
from app.services.errors import ApiError
from app.services.ledger import account_owner_kind, read_accounts
from app.services.sessions import Principal


class AccountService:
    def __init__(self, ctx: RequestContext, principal: Principal) -> None:
        self.ctx = ctx
        self.principal = principal

    async def change_ownership(
        self, account_id: uuid.UUID, change: AccountOwnershipIn
    ) -> AccountOut:
        person_id = self.principal.person_id
        if person_id is None:
            raise ApiError("not_found", "That account wasn't found.")

        async with scoped_session(self.ctx.factory, self.principal.household_id, person_id) as s:
            account = await s.scalar(
                select(Account)
                .where(
                    Account.id == account_id,
                    or_(Account.owner_person_id.is_(None), Account.owner_person_id == person_id),
                )
                # FOR NO KEY UPDATE conflicts with pair writers' FOR SHARE and allows FK checks.
                .with_for_update(key_share=True)
            )
            if account is None:
                raise ApiError("not_found", "That account wasn't found.")

            owner_before = account.owner_person_id
            visibility_before = account.visibility
            owner_after = owner_before
            if change.owner == "me":
                owner_after = person_id
            elif change.owner == "joint":
                owner_after = None
            claiming = owner_before is None and owner_after is not None
            # Service-only check. The database allows any member to claim a joint account.
            if claiming and not self.principal.is_owner:
                raise ApiError("forbidden", "Only the household owner can claim a joint account.")
            if owner_after is None and change.visibility is not None:
                raise ApiError("validation_error", "A joint account has no visibility setting.")

            if claiming:
                # Documents are household-readable under today's RLS. If their read policy
                # becomes per-person, move this check into the database so it fails closed.
                unfinished = (
                    select(ImportRun.id)
                    .join(Document, Document.id == ImportRun.document_id)
                    .where(
                        ImportRun.account_id == account_id,
                        ImportRun.reconcile_status.in_(("pending", "needs_review")),
                        Document.person_id != person_id,
                    )
                    .exists()
                )
                if await s.scalar(select(unfinished)):
                    raise ApiError("conflict", "An import on this account isn't finished yet")

            if owner_before != owner_after:
                has_pairs = (
                    select(Transaction.id)
                    .where(
                        Transaction.account_id == account_id,
                        Transaction.transfer_group_id.is_not(None),
                    )
                    .exists()
                )
                if await s.scalar(select(has_pairs)):
                    raise ApiError("conflict", "This account has paired transfers.")

            visibility_after = change.visibility or ("shared" if claiming else visibility_before)
            if owner_before != owner_after or visibility_before != visibility_after:
                account.owner_person_id = owner_after
                account.visibility = visibility_after
                await s.flush()
                audit.add(
                    s,
                    "account.ownership_changed",
                    household_id=self.principal.household_id,
                    user_id=self.principal.user_id,
                    ip=self.ctx.ip,
                    entity="account",
                    entity_id=account_id,
                    detail={
                        "account_id": str(account_id),
                        "owner_kind_before": account_owner_kind(owner_before, person_id),
                        "owner_kind_after": account_owner_kind(owner_after, person_id),
                        "visibility_before": visibility_before,
                        "visibility_after": visibility_after,
                    },
                )

            (result,) = await read_accounts(s, self.principal, account_id=account_id)
            return result
