"""C4c: rejections, links, owner locks and supersede re-pointing, against real Postgres.

Synthetic data only. The matcher's own rules are in ``tests/domain``; these tests cover what the
writer and the database add on top (Phase 4 contract 3.3, 4.2, 4.4, 4.5 and ADR 0027).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_context import scoped_session
from app.domain.ledger_rules import LedgerRuleError, TransferPairError
from app.models import (
    Account,
    JobRun,
    TransferLegOffer,
    TransferLink,
    TransferRejection,
    TransferSuggestion,
)
from app.services.ledger_service import AccountNotFoundError, LedgerWriter
from app.services.transfer_pairing import pair_transfers
from tests.ledger.test_ledger_sync_verbs import (
    conn_account,
    connector,
    import_row,
    people,
    put,
    row,
    touch,
)
from tests.ledger.test_transfer_pairing import _account, _txn

pytestmark = pytest.mark.services
Factory = async_sessionmaker[AsyncSession]
USER = uuid.uuid4()
WIDE = (date(2000, 1, 1), date(2100, 1, 1))


async def _job(f: Factory, hid: uuid.UUID) -> uuid.UUID:
    jid = uuid.uuid4()
    async with scoped_session(f, hid, None, household_wide=True) as s:
        s.add(
            JobRun(
                id=jid,
                household_id=hid,
                job_name="ledger.refresh",
                idempotency_key=f"refresh:{jid.hex}",
                payload={"household_id": str(hid)},
                max_attempts=3,
            )
        )
    return jid


async def _run(f: Factory, hid: uuid.UUID, lo: date = WIDE[0], hi: date = WIDE[1]) -> Any:
    jid = await _job(f, hid)
    async with scoped_session(f, hid, None, household_wide=True) as s:
        return await pair_transfers(s, hid, lo, hi, job_run_id=jid)


async def _all(f: Factory, hid: uuid.UUID, model: Any) -> Sequence[Any]:
    async with scoped_session(f, hid, None, household_wide=True) as s:
        return (await s.execute(select(model))).scalars().all()


async def _person_writer(
    f: Factory, hid: uuid.UUID, person: uuid.UUID | None, fn: Any, *args: Any, **kw: Any
) -> Any:
    async with scoped_session(f, hid, person) as s:
        return await fn(LedgerWriter(s, hid, user_id=USER), *args, **kw)


async def _owned_pair(
    f: Factory, hid: uuid.UUID, owner: uuid.UUID | None = None
) -> tuple[Any, ...]:
    a = await _account(f, hid, "depository", owner=owner)
    b = await _account(f, hid, "depository", owner=owner)
    out = await _txn(f, hid, a, "-25.00", 4, "TRANSFER TO SAVINGS")
    inn = await _txn(f, hid, b, "25.00", 4, "TRANSFER FROM CHECKING")
    return a, b, out, inn


async def _cross_owner(f: Factory, hid: uuid.UUID, visibility: str = "shared") -> tuple[Any, ...]:
    alex, sam = await people(f, hid)
    a = await _account(f, hid, "depository", owner=alex, visibility=visibility)
    b = await _account(f, hid, "depository", owner=sam, visibility=visibility)
    out = await _txn(f, hid, a, "-40.00", 6, "TRANSFER TO SAM")
    inn = await _txn(f, hid, b, "40.00", 6, "TRANSFER FROM ALEX")
    return alex, sam, a, b, out, inn


# ------------------------------------------------------------------ rejections


async def test_unmark_then_rerun_never_re_pairs(factory: Factory, household: uuid.UUID) -> None:
    _, _, out, inn = await _owned_pair(factory, household)
    assert len((await _run(factory, household)).paired) == 1
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, out)
    rejections = await _all(factory, household, TransferRejection)
    assert [(r.kind, r.transaction_id, r.other_id) for r in rejections] == [("pair", out, inn)]
    report = await _run(factory, household)
    assert not report.paired and not report.skipped
    assert (await row(factory, household, out)).is_transfer is False


async def test_never_a_transfer_writes_a_leg_rejection(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, out, _ = await _owned_pair(factory, household)
    await _run(factory, household)
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, out, never=True)
    assert [r.kind for r in await _all(factory, household, TransferRejection)] == ["leg"]
    assert not (await _run(factory, household)).paired


async def test_a_rejection_committed_before_the_locked_recheck_is_honoured(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, out, inn = await _owned_pair(factory, household)
    await _run(factory, household)
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, out)
    jid = await _job(factory, household)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        with pytest.raises(TransferPairError):
            await LedgerWriter(s, household).apply_transfer_pair(out, inn, job_run_id=jid)


async def test_a_manual_pair_lifts_the_rejection(factory: Factory, household: uuid.UUID) -> None:
    _, _, out, inn = await _owned_pair(factory, household)
    await _run(factory, household)
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, out)
    await _person_writer(factory, household, None, LedgerWriter.mark_transfer_pair, out, inn)
    assert await _all(factory, household, TransferRejection) == []


async def test_delete_one_leg_then_unmark_the_other_leaves_no_orphan(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, out, inn = await _owned_pair(factory, household)
    await _run(factory, household)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await s.execute(text('DELETE FROM "transaction" WHERE id = :i'), {"i": out})
    left = await row(factory, household, inn)
    assert left.is_transfer is False and left.transfer_group_id is None
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, inn)


# ----------------------------------------------------------------- owners, links


async def test_a_pair_across_owners_is_refused(factory: Factory, household: uuid.UUID) -> None:
    _, _, _, _, out, inn = await _cross_owner(factory, household)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        with pytest.raises(TransferPairError):
            await LedgerWriter(s, household, user_id=USER).mark_transfer_pair(out, inn)


async def test_a_cross_owner_edge_is_linked_and_either_person_can_undo_their_leg(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam, _, _, out, inn = await _cross_owner(factory, household)
    report = await _run(factory, household)
    assert not report.paired and len(report.linked) == 1
    (link,) = await _all(factory, household, TransferLink)
    assert (link.origin, link.outflow_id, link.inflow_id) == ("job", out, inn)
    assert link.job_run_id is not None
    for leg in (out, inn):
        r = await row(factory, household, leg)
        assert r.is_transfer is True and r.transfer_group_id is None
    await _person_writer(factory, household, alex, LedgerWriter.unmark_transfer, out)
    assert (await row(factory, household, out)).is_transfer is False
    assert (await row(factory, household, inn)).is_transfer is True  # Sam's leg is Sam's to undo
    assert [r.kind for r in await _all(factory, household, TransferRejection)] == ["pair"]
    assert len(await _all(factory, household, TransferLink)) == 1  # step 0 removes it (C4d)
    await _person_writer(factory, household, sam, LedgerWriter.unmark_transfer, inn)
    assert (await row(factory, household, inn)).is_transfer is False


async def test_a_cross_owner_edge_hinted_on_one_leg_only_is_not_linked(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam = await people(factory, household)
    a = await _account(factory, household, "depository", owner=alex, visibility="shared")
    b = await _account(factory, household, "depository", owner=sam, visibility="shared")
    await _txn(factory, household, a, "-40.00", 6, "TRANSFER TO SAM")
    await _txn(factory, household, b, "40.00", 6, "ACH DEPOSIT")
    report = await _run(factory, household)
    assert not report.linked and not report.paired
    assert [s.reason for s in report.suggested] == ["one_sided_hint"]
    assert await _all(factory, household, TransferLink) == []


async def test_unmarking_a_leg_with_no_visible_link_writes_nothing(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, _, _, _, out, _ = await _cross_owner(factory, household, visibility="private")
    await _run(factory, household)
    assert len(await _all(factory, household, TransferLink)) == 1
    await _person_writer(factory, household, alex, LedgerWriter.unmark_transfer, out)
    assert await _all(factory, household, TransferRejection) == []
    assert len(await _all(factory, household, TransferLink)) == 1


async def test_marking_a_leg_of_a_job_link_converts_it_and_survives_the_other_unmark(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam, _, _, out, inn = await _cross_owner(factory, household)
    await _run(factory, household)
    await _person_writer(factory, household, alex, LedgerWriter.mark_transfer_single, out)
    (link,) = await _all(factory, household, TransferLink)
    assert link.origin == "person"
    await _person_writer(factory, household, sam, LedgerWriter.unmark_transfer, inn)
    (link,) = await _all(factory, household, TransferLink)
    assert link.origin == "person" and (await row(factory, household, out)).is_transfer is True


async def test_a_person_links_the_legs_they_can_write(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, _, _, _, out, inn = await _cross_owner(factory, household)
    link_id = await _person_writer(
        factory, household, alex, LedgerWriter.mark_transfer_link, out, inn
    )
    (link,) = await _all(factory, household, TransferLink)
    assert link.id == link_id and link.origin == "person" and link.job_run_id is None
    assert (await row(factory, household, out)).is_transfer is True
    assert (await row(factory, household, inn)).is_transfer is False  # Sam's leg, not Alex's
    with pytest.raises(TransferPairError):
        await _person_writer(factory, household, alex, LedgerWriter.mark_transfer_link, out, inn)


async def test_dissolve_account_pairs_writes_a_person_link_per_pair(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, _ = await people(factory, household)
    a, b, out, inn = await _owned_pair(factory, household, owner=alex)
    await _run(factory, household)
    assert (await row(factory, household, out)).transfer_group_id is not None
    async with scoped_session(factory, household, alex) as s:
        assert await LedgerWriter(s, household, user_id=USER).dissolve_account_pairs(a) == 1
    (link,) = await _all(factory, household, TransferLink)
    assert (link.origin, link.outflow_id, link.inflow_id) == ("person", out, inn)
    for leg in (out, inn):
        r = await row(factory, household, leg)
        assert r.is_transfer is True and r.transfer_group_id is None
    async with scoped_session(factory, household, alex) as s:
        assert await LedgerWriter(s, household, user_id=USER).dissolve_account_pairs(b) == 0


# ------------------------------------------------------------------ owner locks


async def test_the_owner_trigger_refuses_while_a_pair_remains(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam = await people(factory, household)
    a, _, _, _ = await _owned_pair(factory, household, owner=alex)
    await _run(factory, household)

    async def change() -> None:
        async with scoped_session(factory, household, None, household_wide=True) as s:
            await s.execute(update(Account).where(Account.id == a).values(owner_person_id=sam))

    with pytest.raises(DBAPIError) as raised:
        await change()
    assert getattr(raised.value.orig, "sqlstate", None) == "23514"
    async with scoped_session(factory, household, alex) as s:
        await LedgerWriter(s, household, user_id=USER).dissolve_account_pairs(a)
    await change()


async def test_an_owner_change_and_a_job_pairing_interleaved_make_no_cross_owner_group(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam = await people(factory, household)
    a, _, out, inn = await _owned_pair(factory, household, owner=alex)
    jid = await _job(factory, household)

    async def job() -> None:
        async with scoped_session(factory, household, None, household_wide=True) as s:
            await LedgerWriter(s, household).apply_transfer_pair(out, inn, job_run_id=jid)

    async with scoped_session(factory, household, None, household_wide=True) as s:
        # A1's order: the account row first, ``FOR NO KEY UPDATE``, then the owner UPDATE.
        await s.execute(select(Account).where(Account.id == a).with_for_update(key_share=True))
        task = asyncio.create_task(job())
        await asyncio.sleep(0.5)
        assert not task.done(), "the pair writer must wait for the owner change"
        await s.execute(update(Account).where(Account.id == a).values(owner_person_id=sam))
    with pytest.raises(TransferPairError):
        await task
    for leg in (out, inn):
        assert (await row(factory, household, leg)).transfer_group_id is None


async def test_a_person_session_that_cannot_lock_both_accounts_cannot_pair(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, sam = await people(factory, household)
    a = await _account(factory, household, "depository", owner=alex, visibility="shared")
    b = await _account(factory, household, "depository", owner=sam, visibility="shared")
    out = await _txn(factory, household, a, "-5.00", 4)
    inn = await _txn(factory, household, b, "5.00", 4)
    with pytest.raises(AccountNotFoundError):
        await _person_writer(factory, household, alex, LedgerWriter.mark_transfer_pair, out, inn)


# ------------------------------------------------------------------- provenance


async def test_the_auto_writers_need_a_user_or_a_household_wide_job_run(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, out, inn = await _owned_pair(factory, household)
    jid = await _job(factory, household)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        w = LedgerWriter(s, household)
        for call in (
            w.apply_transfer_pair(out, inn),
            w.apply_transfer_link(out, inn),
            pair_transfers(s, household, *WIDE),
        ):
            with pytest.raises(LedgerRuleError):
                await call
    async with scoped_session(factory, household, None) as s:  # not household-wide
        with pytest.raises(LedgerRuleError):
            await LedgerWriter(s, household).apply_transfer_pair(out, inn, job_run_id=jid)
        with pytest.raises(LedgerRuleError):
            await pair_transfers(s, household, *WIDE, job_run_id=jid)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household).apply_transfer_pair(out, inn, job_run_id=jid)


# ---------------------------------------------------------------- supersession


async def _superseding_setup(f: Factory, hid: uuid.UUID) -> tuple[uuid.UUID, ...]:
    acct = await conn_account(f, hid)
    other = await conn_account(f, hid)
    old = await import_row(f, hid, acct, "-30.00")
    await touch(f, hid, old, description_raw="TRANSFER OUT")
    partner = await put(f, hid, connector(other, "ext-p", "30.00", description_raw="TRANSFER IN"))
    new = await put(f, hid, connector(acct, "ext-1", "-30.00", description_raw="TRANSFER OUT"))
    return acct, other, old, partner, new


async def test_supersede_moves_a_rejection_and_a_rerun_does_not_re_pair_the_winner(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, old, partner, new = await _superseding_setup(factory, household)
    await _person_writer(factory, household, None, LedgerWriter.mark_transfer_pair, old, partner)
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, old)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).supersede_transaction(old, new)
    (rej,) = await _all(factory, household, TransferRejection)
    assert (rej.transaction_id, rej.other_id) == (new, partner)
    report = await _run(factory, household)
    assert not report.paired and not report.linked


async def test_leg_rejection_follows_supersede_and_unsupersede(
    factory: Factory, household: uuid.UUID
) -> None:
    _, _, old, partner, new = await _superseding_setup(factory, household)
    await _person_writer(factory, household, None, LedgerWriter.mark_transfer_pair, old, partner)
    await _person_writer(factory, household, None, LedgerWriter.unmark_transfer, old, never=True)

    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).supersede_transaction(old, new)
    (rej,) = await _all(factory, household, TransferRejection)
    assert (rej.kind, rej.transaction_id, rej.other_id) == ("leg", new, None)
    report = await _run(factory, household)
    assert not report.paired and not report.linked
    assert (await row(factory, household, new)).is_transfer is False

    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).unsupersede_transaction(old)
    (rej,) = await _all(factory, household, TransferRejection)
    assert (rej.kind, rej.transaction_id, rej.other_id) == ("leg", old, None)


async def test_supersede_then_unsupersede_puts_rejections_and_links_back(
    factory: Factory, household: uuid.UUID
) -> None:
    acct, other, old, partner, new = await _superseding_setup(factory, household)
    third = await put(factory, household, connector(other, "ext-t", "30.00"))
    async with scoped_session(factory, household, None, household_wide=True) as s:
        s.add(
            TransferRejection(
                household_id=household,
                kind="pair",
                transaction_id=old,
                transaction_account_id=acct,
                other_id=partner,
                other_account_id=other,
            )
        )
        s.add(
            TransferLink(
                household_id=household,
                outflow_id=old,
                outflow_account_id=acct,
                inflow_id=third,
                inflow_account_id=other,
                origin="person",
            )
        )
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).supersede_transaction(old, new)
    (rej,) = await _all(factory, household, TransferRejection)
    (link,) = await _all(factory, household, TransferLink)
    assert (rej.transaction_id, link.outflow_id) == (new, new)  # a link follows its leg
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).unsupersede_transaction(old)
    (rej,) = await _all(factory, household, TransferRejection)
    (link,) = await _all(factory, household, TransferLink)
    assert (rej.transaction_id, rej.other_id, link.outflow_id) == (old, partner, old)


async def test_supersede_deletes_the_old_rows_suggestions_and_offers(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, _ = await people(factory, household)
    acct, other, old, partner, new = await _superseding_setup(factory, household)
    async with scoped_session(factory, household, None, household_wide=True) as s:
        s.add(
            TransferSuggestion(
                household_id=household,
                person_id=alex,
                outflow_id=old,
                outflow_account_id=acct,
                inflow_id=partner,
                inflow_account_id=other,
                reason="likely",
                days_apart=0,
                hints=2,
            )
        )
        s.add(
            TransferLegOffer(
                household_id=household,
                person_id=alex,
                transaction_id=old,
                transaction_account_id=acct,
                state="open",
            )
        )
    async with scoped_session(factory, household, None, household_wide=True) as s:
        await LedgerWriter(s, household, user_id=USER).supersede_transaction(old, new)
    assert await _all(factory, household, TransferSuggestion) == []
    assert await _all(factory, household, TransferLegOffer) == []
    assert (await row(factory, household, new)).superseded_by_id is None


# ------------------------------------------------------------- link guard


async def _job_link(f: Factory, hid: uuid.UUID) -> tuple[uuid.UUID, TransferLink]:
    alex, *_ = await _cross_owner(f, hid)
    await _run(f, hid)
    (link,) = await _all(f, hid, TransferLink)
    return alex, link


async def _update_link(
    f: Factory, hid: uuid.UUID, person: uuid.UUID | None, link: uuid.UUID, **values: Any
) -> None:
    async with scoped_session(f, hid, person, household_wide=person is None) as s:
        await s.execute(update(TransferLink).where(TransferLink.id == link).values(**values))


async def test_link_guard_lets_a_person_change_origin_only_from_job_to_person(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, found = await _job_link(factory, household)
    link = found.id
    await _update_link(factory, household, alex, link, origin="person")
    with pytest.raises(DBAPIError) as raised:
        await _update_link(factory, household, alex, link, origin="job")
    assert getattr(raised.value.orig, "sqlstate", None) == "42501"
    # Household-wide callers (step 0, the supersede trigger) may do anything.
    await _update_link(factory, household, None, link, origin="job")


@pytest.mark.parametrize("column", ["outflow_id", "inflow_account_id", "outflow_account_id"])
async def test_link_guard_refuses_leg_and_account_changes_from_a_person_session(
    factory: Factory, household: uuid.UUID, column: str
) -> None:
    alex, link = await _job_link(factory, household)
    value = {
        "outflow_id": None,
        "inflow_account_id": link.outflow_account_id,
        "outflow_account_id": link.inflow_account_id,
    }[column]
    with pytest.raises(DBAPIError) as raised:
        await _update_link(factory, household, alex, link.id, **{column: value})
    assert getattr(raised.value.orig, "sqlstate", None) == "42501"


async def test_deleting_a_leg_nulls_the_link_even_from_a_person_session(
    factory: Factory, household: uuid.UUID
) -> None:
    alex, _ = await people(factory, household)
    _, _, out, inn = await _owned_pair(factory, household, owner=alex)
    async with scoped_session(factory, household, alex) as s:
        await LedgerWriter(s, household, user_id=USER).mark_transfer_link(out, inn)
    async with scoped_session(factory, household, alex) as s:
        await s.execute(text('DELETE FROM "transaction" WHERE id = :i'), {"i": out})
    (link,) = await _all(factory, household, TransferLink)
    assert link.outflow_id is None and link.inflow_id == inn
