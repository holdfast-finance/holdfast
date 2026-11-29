"""RLS and schema checks for the transfer correction tables (0013), as holdfast_app."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_context import scoped_session
from app.models import (
    TransferLegOffer,
    TransferLink,
    TransferRejection,
    TransferSuggestion,
)
from tests.ledger.test_ledger_sync_verbs import people
from tests.ledger.test_transfer_pairing import _account, _txn
from tests.models.conftest import TRANSFER_TABLES

pytestmark = pytest.mark.services
Factory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class World:
    hid: uuid.UUID
    alex: uuid.UUID
    sam: uuid.UUID
    t: dict[str, uuid.UUID]  # transaction per account label
    a: dict[str, uuid.UUID]  # account per label


async def _world(f: Factory, hid: uuid.UUID) -> World:
    alex, sam = await people(f, hid)
    accounts = {
        "private": await _account(f, hid, "depository", owner=alex, visibility="private"),
        "shared": await _account(f, hid, "depository", owner=alex, visibility="shared"),
        "shared2": await _account(f, hid, "depository", owner=alex, visibility="shared"),
        "joint": await _account(f, hid, "depository", visibility="private"),
    }
    txns = {k: await _txn(f, hid, v, "-5.00", 4) for k, v in accounts.items()}
    return World(hid, alex, sam, txns, accounts)


def _rejection(w: World, x: str, y: str | None) -> TransferRejection:
    return TransferRejection(
        household_id=w.hid,
        kind="leg" if y is None else "pair",
        transaction_id=w.t[x],
        transaction_account_id=w.a[x],
        other_id=None if y is None else w.t[y],
        other_account_id=None if y is None else w.a[y],
    )


def _link(w: World, x: str, y: str) -> TransferLink:
    return TransferLink(
        household_id=w.hid,
        outflow_id=w.t[x],
        outflow_account_id=w.a[x],
        inflow_id=w.t[y],
        inflow_account_id=w.a[y],
        origin="person",
    )


async def _seed(f: Factory, hid: uuid.UUID, *rows: Any) -> None:
    async with scoped_session(f, hid, None, household_wide=True) as s:
        for r in rows:
            s.add(r)


async def _count(f: Factory, hid: uuid.UUID, person: uuid.UUID | None, model: Any) -> int:
    async with scoped_session(f, hid, person, household_wide=person is None) as s:
        return len((await s.execute(select(model))).scalars().all())


async def test_a_rejection_is_visible_to_anyone_who_sees_both_legs(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)
    await _seed(
        factory, household, _rejection(w, "private", "joint"), _rejection(w, "shared", "joint")
    )
    assert await _count(factory, household, w.alex, TransferRejection) == 2
    assert await _count(factory, household, w.sam, TransferRejection) == 1  # Alex's private leg
    assert await _count(factory, household, None, TransferRejection) == 2


async def test_a_rejection_needs_a_writable_leg_to_insert_or_delete(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)
    await _seed(
        factory, household, _rejection(w, "shared", "shared2"), _rejection(w, "shared", "joint")
    )
    async with scoped_session(factory, household, w.sam) as s:
        # Sam sees both rows but can write only the joint leg.
        result = await s.execute(delete(TransferRejection))
        assert result.rowcount == 1  # type: ignore[attr-defined]
    async with scoped_session(factory, household, w.sam) as s:
        s.add(_rejection(w, "shared", "shared2"))
        with pytest.raises(DBAPIError) as raised:
            await s.flush()
        assert getattr(raised.value.orig, "sqlstate", None) == "42501"
        await s.rollback()
    async with scoped_session(factory, household, w.sam) as s:
        s.add(_rejection(w, "joint", None))  # a joint leg is Sam's to write
        await s.flush()


async def test_a_suggestion_is_visible_only_to_its_person(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)

    def suggestion(person: uuid.UUID) -> TransferSuggestion:
        return TransferSuggestion(
            household_id=w.hid,
            person_id=person,
            outflow_id=w.t["shared"],
            outflow_account_id=w.a["shared"],
            inflow_id=w.t["joint"],
            inflow_account_id=w.a["joint"],
            reason="likely",
            days_apart=0,
            hints=2,
        )

    await _seed(factory, household, suggestion(w.alex))
    assert await _count(factory, household, w.alex, TransferSuggestion) == 1
    assert await _count(factory, household, w.sam, TransferSuggestion) == 0
    async with scoped_session(factory, household, w.sam) as s:
        s.add(suggestion(w.alex))  # a row for someone else fails the WITH CHECK
        with pytest.raises(DBAPIError) as raised:
            await s.flush()
        assert getattr(raised.value.orig, "sqlstate", None) == "42501"
        await s.rollback()


async def test_a_leg_offer_is_visible_to_its_person_while_they_can_write_the_leg(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)
    await _seed(
        factory,
        household,
        TransferLegOffer(
            household_id=w.hid,
            person_id=w.sam,
            transaction_id=w.t["shared"],  # visible to Sam, writable only by Alex
            transaction_account_id=w.a["shared"],
            state="open",
        ),
        TransferLegOffer(
            household_id=w.hid,
            person_id=w.sam,
            transaction_id=w.t["joint"],
            transaction_account_id=w.a["joint"],
            state="open",
        ),
    )
    assert await _count(factory, household, w.sam, TransferLegOffer) == 1
    assert await _count(factory, household, w.alex, TransferLegOffer) == 0


async def test_only_a_household_wide_session_deletes_a_link(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)
    await _seed(factory, household, _link(w, "shared", "joint"))
    async with scoped_session(factory, household, w.alex) as s:
        assert (await s.execute(delete(TransferLink))).rowcount == 0  # type: ignore[attr-defined]
    assert await _count(factory, household, None, TransferLink) == 1
    async with scoped_session(factory, household, None, household_wide=True) as s:
        assert (await s.execute(delete(TransferLink))).rowcount == 1  # type: ignore[attr-defined]


async def test_a_link_is_insertable_by_the_owner_of_either_leg(
    factory: Factory, household: uuid.UUID
) -> None:
    w = await _world(factory, household)
    async with scoped_session(factory, household, w.sam) as s:
        s.add(_link(w, "shared", "joint"))  # Sam writes the joint leg
        await s.flush()
    async with scoped_session(factory, household, w.sam) as s:
        s.add(_link(w, "shared2", "private"))  # the private leg is invisible to Sam
        with pytest.raises(DBAPIError):
            await s.flush()
        await s.rollback()


@pytest.mark.parametrize("model", [TransferRejection, TransferSuggestion, TransferLegOffer])
async def test_the_app_role_has_no_update_grant_on_append_only_tables(
    factory: Factory, household: uuid.UUID, model: Any
) -> None:
    async with scoped_session(factory, household, None, household_wide=True) as s:
        with pytest.raises(DBAPIError) as raised:
            await s.execute(update(model).values(created_at=model.created_at))
        assert getattr(raised.value.orig, "sqlstate", None) == "42501"


def test_insert_policies_use_with_check_and_delete_policies_use_using(owner_engine: Engine) -> None:
    with owner_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT tablename, cmd, qual, with_check FROM pg_policies"
                " WHERE schemaname = 'public' AND policyname LIKE 'person_%'"
                " AND tablename = ANY(:t)"
            ),
            {"t": list(TRANSFER_TABLES)},
        ).all()
    by = {(r[0], r[1]): (r[2], r[3]) for r in rows}
    for table in TRANSFER_TABLES:
        assert by[table, "INSERT"][0] is None and by[table, "INSERT"][1]
        assert by[table, "DELETE"][0] and by[table, "DELETE"][1] is None
        assert by[table, "SELECT"][0]
    assert "app_household_wide" in by["transfer_link", "DELETE"][0]
    assert "account_writable" not in by["transfer_link", "DELETE"][0]
    assert ("transfer_link", "UPDATE") in by
    assert not any(t != "transfer_link" and cmd == "UPDATE" for t, cmd in by)


def test_every_leg_account_column_has_a_composite_fk_to_account(owner_engine: Engine) -> None:
    with owner_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT cl.relname, a.attname FROM pg_attribute a"
                " JOIN pg_class cl ON cl.oid = a.attrelid"
                " WHERE cl.relname = ANY(:t) AND a.attname LIKE '%account_id' AND a.attnum > 0"
            ),
            {"t": list(TRANSFER_TABLES)},
        ).all()
        covered = {
            (r[0], r[1])
            for r in c.execute(
                text(
                    "SELECT con.conrelid::regclass::text, a.attname FROM pg_constraint con"
                    " JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]"
                    " WHERE con.contype = 'f' AND con.confrelid = 'public.account'::regclass"
                    " AND array_length(con.conkey, 1) = 2"
                )
            )
        }
    assert rows
    assert {(t, col) for t, col in rows} <= covered


def test_trigger_functions_pin_their_search_path_and_run_as_the_invoker(
    owner_engine: Engine,
) -> None:
    names = (
        "account_guard_transfer_owner",
        "transaction_dissolve_orphan",
        "transaction_supersede_repoint",
        "transfer_link_guard",
    )
    with owner_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT proname, prosecdef, proconfig::text FROM pg_proc"
                " WHERE pronamespace = 'public'::regnamespace AND proname = ANY(:n)"
            ),
            {"n": list(names)},
        ).all()
    assert {r[0] for r in rows} == set(names)
    for _, secdef, config in rows:
        assert secdef is False and "search_path=pg_catalog, public, pg_temp" in config
