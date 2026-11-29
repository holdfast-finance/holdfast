"""C4e: transfer fields, review list, accept, reject, leg offers and manual pairs.

All values are invented. Rows are seeded as a household-wide job and driven through the real app
as the signed-in people, so RLS applies exactly as in production.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import select

from app.db_context import scoped_session
from app.models import (
    Transaction,
    TransferLegOffer,
    TransferLink,
    TransferRejection,
    TransferSuggestion,
)
from tests.api.conftest import Owner
from tests.api.test_ledger_category import World, _tx, _world


async def _suggest(
    app: FastAPI,
    w: World,
    person: uuid.UUID,
    out: tuple[str, uuid.UUID],
    inn: tuple[str, uuid.UUID],
) -> uuid.UUID:
    """A ``likely`` suggestion for ``person`` between two (account name, transaction id) legs."""
    async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
        row = TransferSuggestion(
            household_id=w.hid,
            person_id=person,
            outflow_id=out[1],
            outflow_account_id=w.acct[out[0]],
            inflow_id=inn[1],
            inflow_account_id=w.acct[inn[0]],
            reason="likely",
            days_apart=0,
            hints=2,
        )
        s.add(row)
        await s.flush()
        return row.id


async def _move(app: FastAPI, w: World, a: str, b: str, amount: str = "50.00") -> tuple[Any, Any]:
    out = await _tx(app, w.hid, w.acct[a], f"Example move out {a}", f"-{amount}")
    inn = await _tx(app, w.hid, w.acct[b], f"Example move in {b}", amount)
    return out, inn


async def _one(client: httpx.AsyncClient, tid: uuid.UUID) -> dict[str, Any]:
    r = await client.get(f"/api/transactions/{tid}")
    assert r.status_code == 200
    return r.json()


async def test_mark_unmark_and_fields(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        tid = w.tx["mine_private"]
        row = await _one(owner.client, tid)
        assert row["transfer_group_id"] is None and row["transfer_counterpart_id"] is None
        r = await owner.client.post(f"/api/transactions/{tid}/transfer/mark")
        assert r.status_code == 200 and r.json()["is_transfer"] is True
        assert (
            await owner.client.post(f"/api/transactions/{tid}/transfer/mark")
        ).status_code == 409
        r = await owner.client.post(f"/api/transactions/{tid}/transfer/unmark", json={})
        assert r.status_code == 200
        assert [x["is_transfer"] for x in r.json()["legs"]] == [False]
        # Not a transfer any more; and another person's row is a 404.
        assert (
            await owner.client.post(f"/api/transactions/{tid}/transfer/unmark")
        ).status_code == 409
        other = w.tx["sam_shared"]
        assert (
            await owner.client.post(f"/api/transactions/{other}/transfer/mark")
        ).status_code == 404
        assert (await _one(owner.client, other))["is_transfer"] is False
    finally:
        await w.sam_client.aclose()


async def test_manual_pair_sets_group_and_counterpart(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        out, inn = await _move(app, w, "mine_private", "mine_shared")
        r = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(out), "inflow_id": str(inn)}
        )
        assert r.status_code == 200
        body = r.json()
        assert [x["id"] for x in body["legs"]] == [str(out), str(inn)]
        assert {x["transfer_group_id"] for x in body["legs"]} == {body["group_id"]}
        assert [x["transfer_counterpart_id"] for x in body["legs"]] == [str(inn), str(out)]
        assert [x["amount"] for x in body["legs"]] == ["-50.00", "50.00"]
        # Already a transfer.
        again = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(out), "inflow_id": str(inn)}
        )
        assert again.status_code == 409
        # Unmarking one leg dissolves both.
        r = await owner.client.post(f"/api/transactions/{out}/transfer/unmark", json={})
        assert {x["is_transfer"] for x in r.json()["legs"]} == {False}
        assert len(r.json()["legs"]) == 2
    finally:
        await w.sam_client.aclose()


async def test_pair_rejects_bad_edges(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        out, inn = await _move(app, w, "mine_private", "mine_shared")
        odd = await _tx(app, w.hid, w.acct["mine_shared"], "Example odd", "40.00")
        swapped = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(inn), "inflow_id": str(out)}
        )
        assert swapped.status_code == 409
        amounts = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(out), "inflow_id": str(odd)}
        )
        assert amounts.status_code == 409
        # Different owners (Sam's shared account is visible to me but not mine to write).
        theirs = await _tx(app, w.hid, w.acct["sam_shared"], "Example in", "50.00")
        owners = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(out), "inflow_id": str(theirs)}
        )
        assert owners.status_code in (404, 409)
        missing = await owner.client.post(
            "/api/transfers/pairs",
            json={"outflow_id": str(out), "inflow_id": str(uuid.uuid4())},
        )
        assert missing.status_code == 404
        assert (await _one(owner.client, out))["is_transfer"] is False
    finally:
        await w.sam_client.aclose()


async def test_accept_paired_and_review_list(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        out, inn = await _move(app, w, "mine_private", "mine_shared")
        sid = await _suggest(app, w, w.me, ("mine_private", out), ("mine_shared", inn))
        page = (await owner.client.get("/api/transfers/review")).json()
        assert page["offers"] == [] and page["next_cursor"] is None
        [group] = page["groups"]
        assert group["key"] == str(sid)
        assert {x["id"] for x in group["legs"]} == {str(out), str(inn)}
        [edge] = group["edges"]
        assert edge["suggestion_id"] == str(sid)
        assert edge["can_pair"] is True and edge["can_mark_legs"] is True
        assert (await owner.client.get("/api/ledger/status")).json()["transfer_review_count"] == 1

        r = await owner.client.post(f"/api/transfers/suggestions/{sid}/accept")
        assert r.status_code == 200
        body = r.json()
        assert body["result"] == "paired"
        assert {x["transfer_group_id"] for x in body["legs"]} != {None}
        assert (await owner.client.get("/api/transfers/review")).json()["groups"] == []
        assert (await owner.client.get("/api/ledger/status")).json()["transfer_review_count"] == 0
        # Accepting again: the legs are already a pair.
        assert (
            await owner.client.post(f"/api/transfers/suggestions/{sid}/accept")
        ).status_code == 409
        # Someone else's suggestion id is a 404.
        assert (
            await w.sam_client.post(f"/api/transfers/suggestions/{sid}/accept")
        ).status_code == 404
    finally:
        await w.sam_client.aclose()


async def test_accept_linked_and_second_person_still_sees_their_half(
    app: FastAPI, owner: Owner
) -> None:
    w = await _world(app, owner)
    try:
        out, inn = await _move(app, w, "mine_shared", "sam_shared", "75.00")
        mine = await _suggest(app, w, w.me, ("mine_shared", out), ("sam_shared", inn))
        theirs = await _suggest(app, w, w.sam, ("mine_shared", out), ("sam_shared", inn))
        [edge] = (await owner.client.get("/api/transfers/review")).json()["groups"][0]["edges"]
        assert edge["can_pair"] is False and edge["can_mark_legs"] is True

        r = await owner.client.post(f"/api/transfers/suggestions/{mine}/accept")
        assert r.status_code == 200 and r.json()["result"] == "linked"
        legs = {x["id"]: x for x in r.json()["legs"]}
        assert legs[str(out)]["is_transfer"] is True
        assert legs[str(inn)]["is_transfer"] is False  # not mine to mark
        assert legs[str(out)]["transfer_group_id"] is None
        assert legs[str(out)]["transfer_counterpart_id"] == str(inn)
        async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
            links = (await s.execute(select(TransferLink))).scalars().all()
        assert [(x.outflow_id, x.inflow_id, x.origin) for x in links] == [(out, inn, "person")]

        # My group is gone (my only writable leg is marked); Sam's half is still there.
        assert (await owner.client.get("/api/transfers/review")).json()["groups"] == []
        [group] = (await w.sam_client.get("/api/transfers/review")).json()["groups"]
        assert group["key"] == str(theirs)
        assert group["edges"][0]["can_mark_legs"] is True
        assert (await w.sam_client.get("/api/ledger/status")).json()["transfer_review_count"] == 1

        r = await w.sam_client.post(f"/api/transfers/suggestions/{theirs}/accept")
        assert r.status_code == 200 and r.json()["result"] == "linked"
        assert (await _one(w.sam_client, inn))["is_transfer"] is True
        assert (await w.sam_client.get("/api/transfers/review")).json()["groups"] == []
    finally:
        await w.sam_client.aclose()


async def test_accept_conflicts_when_a_leg_changed(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        out, inn = await _move(app, w, "mine_private", "mine_shared")
        sid = await _suggest(app, w, w.me, ("mine_private", out), ("mine_shared", inn))
        other = await _tx(app, w.hid, w.acct["mine_shared"], "Example other in", "50.00")
        paired = await owner.client.post(
            "/api/transfers/pairs", json={"outflow_id": str(out), "inflow_id": str(other)}
        )
        assert paired.status_code == 200
        r = await owner.client.post(f"/api/transfers/suggestions/{sid}/accept")
        assert r.status_code == 409
        assert (await _one(owner.client, inn))["is_transfer"] is False
    finally:
        await w.sam_client.aclose()


async def test_reject_pair_versus_legs(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        a_out, a_in = await _move(app, w, "mine_private", "mine_shared")
        b_out, b_in = await _move(app, w, "mine_private", "mine_shared", "20.00")
        pair_sid = await _suggest(app, w, w.me, ("mine_private", a_out), ("mine_shared", a_in))
        legs_sid = await _suggest(app, w, w.me, ("mine_private", b_out), ("mine_shared", b_in))

        r = await owner.client.post(f"/api/transfers/suggestions/{pair_sid}/reject", json={})
        assert r.status_code == 204
        r = await owner.client.post(
            f"/api/transfers/suggestions/{legs_sid}/reject", json={"scope": "legs"}
        )
        assert r.status_code == 204
        async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
            rows = (await s.execute(select(TransferRejection))).scalars().all()
        assert sorted(x.kind for x in rows) == ["leg", "leg", "pair"]
        assert {(x.transaction_id, x.other_id) for x in rows} == {
            (a_out, a_in),
            (b_out, None),
            (b_in, None),
        }
        assert {x.rejected_by_person_id for x in rows} == {w.me}
        assert (await owner.client.get("/api/transfers/review")).json()["groups"] == []
        bad = await owner.client.post(
            f"/api/transfers/suggestions/{pair_sid}/reject", json={"scope": "both"}
        )
        assert bad.status_code == 422
        missing = await owner.client.post(f"/api/transfers/suggestions/{uuid.uuid4()}/reject")
        assert missing.status_code == 404
    finally:
        await w.sam_client.aclose()


async def test_reject_after_the_pair_committed_is_a_conflict(app: FastAPI, owner: Owner) -> None:
    """4.2: a rejection re-checks under the legs' locks. A pair that committed first wins, and
    the reject returns 409 without recording anything (deterministic: the pair commits first)."""
    w = await _world(app, owner)
    try:
        a_out, a_in = await _move(app, w, "mine_private", "mine_shared")
        b_out, b_in = await _move(app, w, "mine_private", "mine_shared", "20.00")
        pair_sid = await _suggest(app, w, w.me, ("mine_private", a_out), ("mine_shared", a_in))
        legs_sid = await _suggest(app, w, w.me, ("mine_private", b_out), ("mine_shared", b_in))
        for out_id, in_id in ((a_out, a_in), (b_out, b_in)):
            r = await owner.client.post(
                "/api/transfers/pairs", json={"outflow_id": str(out_id), "inflow_id": str(in_id)}
            )
            assert r.status_code == 200, r.text

        r = await owner.client.post(f"/api/transfers/suggestions/{pair_sid}/reject", json={})
        assert r.status_code == 409, r.text
        r = await owner.client.post(
            f"/api/transfers/suggestions/{legs_sid}/reject", json={"scope": "legs"}
        )
        assert r.status_code == 409, r.text
        async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
            assert (await s.execute(select(TransferRejection))).scalars().all() == []
    finally:
        await w.sam_client.aclose()


async def _offer(app: FastAPI, w: World, person: uuid.UUID, acct: str, tid: uuid.UUID) -> uuid.UUID:
    async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
        row = TransferLegOffer(
            household_id=w.hid,
            person_id=person,
            transaction_id=tid,
            transaction_account_id=w.acct[acct],
            state="open",
        )
        s.add(row)
        await s.flush()
        return row.id


async def test_leg_offer_shows_only_the_readers_leg(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        # A link between my leg and Sam's private leg: I can't see his.
        out = await _tx(app, w.hid, w.acct["mine_private"], "Example out", "-30.00")
        inn = await _tx(app, w.hid, w.acct["sam_private"], "Example in", "30.00")
        async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
            s.add(
                TransferLink(
                    household_id=w.hid,
                    outflow_id=out,
                    outflow_account_id=w.acct["mine_private"],
                    inflow_id=inn,
                    inflow_account_id=w.acct["sam_private"],
                    origin="person",
                )
            )
        offer = await _offer(app, w, w.me, "mine_private", out)
        page = (await owner.client.get("/api/transfers/review")).json()
        assert page["groups"] == []
        [item] = page["offers"]
        assert item["offer_id"] == str(offer)
        assert item["leg"]["id"] == str(out)
        assert item["leg"]["transfer_counterpart_id"] is None
        assert str(inn) not in (await owner.client.get("/api/transfers/review")).text
        assert (await owner.client.get("/api/ledger/status")).json()["transfer_review_count"] == 1
        # Sam can't act on my offer.
        assert (await w.sam_client.post(f"/api/transfers/offers/{offer}/accept")).status_code == 404

        r = await owner.client.post(f"/api/transfers/offers/{offer}/accept")
        assert r.status_code == 200
        assert r.json()["id"] == str(out) and r.json()["is_transfer"] is True
        assert r.json()["transfer_counterpart_id"] is None
        assert (await owner.client.get("/api/transfers/review")).json()["offers"] == []
        # Accepting again: the leg is already a transfer.
        assert (await owner.client.post(f"/api/transfers/offers/{offer}/accept")).status_code == 409
    finally:
        await w.sam_client.aclose()


async def test_decline_offer(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        tid = w.tx["mine_private"]
        offer = await _offer(app, w, w.me, "mine_private", tid)
        r = await owner.client.post(f"/api/transfers/offers/{offer}/decline")
        assert r.status_code == 204
        async with scoped_session(app.state.session_factory, w.hid, None, household_wide=True) as s:
            states = (await s.execute(select(TransferLegOffer.state))).scalars().all()
        assert states == ["declined"]
        assert (await owner.client.get("/api/transfers/review")).json()["offers"] == []
        # No open offer left.
        assert (
            await owner.client.post(f"/api/transfers/offers/{offer}/decline")
        ).status_code == 404
        assert (
            await owner.client.post(f"/api/transfers/offers/{uuid.uuid4()}/accept")
        ).status_code == 404
    finally:
        await w.sam_client.aclose()


async def test_review_pages_newest_first(app: FastAPI, owner: Owner) -> None:
    w = await _world(app, owner)
    try:
        keys = []
        for day in (3, 9, 6):
            async with scoped_session(
                app.state.session_factory, w.hid, None, household_wide=True
            ) as s:
                legs = []
                for acct, amt in (("mine_private", "-12.00"), ("mine_shared", "12.00")):
                    t = Transaction(
                        household_id=w.hid,
                        account_id=w.acct[acct],
                        posted_date=date(2026, 2, day),
                        amount=Decimal(amt),
                        description_raw=f"Example day {day}",
                        source="manual",
                    )
                    s.add(t)
                    legs.append(t)
                await s.flush()
                ids = (legs[0].id, legs[1].id)
            keys.append(
                (
                    day,
                    await _suggest(app, w, w.me, ("mine_private", ids[0]), ("mine_shared", ids[1])),
                )
            )
        first = (await owner.client.get("/api/transfers/review?limit=2")).json()
        assert len(first["groups"]) == 2 and first["next_cursor"]
        second = (
            await owner.client.get(f"/api/transfers/review?limit=2&cursor={first['next_cursor']}")
        ).json()
        got = [g["key"] for g in first["groups"] + second["groups"]]
        assert got == [str(k) for _, k in sorted(keys, reverse=True)]
        assert second["next_cursor"] is None
        assert (await owner.client.get("/api/transfers/review?limit=0")).status_code == 422
        assert (await owner.client.get("/api/transfers/review?cursor=bad")).status_code == 422
    finally:
        await w.sam_client.aclose()
