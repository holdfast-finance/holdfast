"""Budget status and writes against real Postgres as holdfast_app. Synthetic data."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_context import scoped_session
from app.models import (
    Account,
    AuditLog,
    Budget,
    BudgetLine,
    BudgetLineAmount,
    Category,
    Person,
    Transaction,
    TransactionSplit,
)
from app.services.budgets import (
    BudgetService,
    LineIn,
    budget_history,
    budget_status,
    default_currency,
)
from app.services.context import RequestContext
from app.services.errors import ApiError
from app.services.sessions import Principal

pytestmark = pytest.mark.services
D = Decimal
Factory = async_sessionmaker[AsyncSession]
DAY = date(2026, 3, 10)
MARCH = date(2026, 3, 1)


async def _person(f: Factory, hid: uuid.UUID, name: str) -> uuid.UUID:
    pid = uuid.uuid4()
    async with scoped_session(f, hid, None, household_wide=True) as s:
        s.add(Person(id=pid, household_id=hid, display_name=name, filing_role="primary"))
    return pid


async def _category(f: Factory, hid: uuid.UUID, name: str, kind: str = "expense") -> uuid.UUID:
    cid = uuid.uuid4()
    async with scoped_session(f, hid, None, household_wide=True) as s:
        s.add(
            Category(
                id=cid,
                household_id=hid,
                slug=f"custom.{cid.hex}",
                name=name,
                kind=kind,
                counts_toward_spending=kind == "expense",
            )
        )
    return cid


async def _account(
    f: Factory,
    hid: uuid.UUID,
    owner: uuid.UUID,
    *,
    visibility: str = "shared",
    currency: str = "USD",
    hidden: bool = False,
) -> uuid.UUID:
    aid = uuid.uuid4()
    async with scoped_session(f, hid, None, household_wide=True) as s:
        s.add(
            Account(
                id=aid,
                household_id=hid,
                source="manual",
                name="Example",
                type="depository",
                currency=currency,
                owner_person_id=owner,
                visibility=visibility,
                is_hidden=hidden,
            )
        )
    return aid


async def _txn(
    f: Factory,
    hid: uuid.UUID,
    account: uuid.UUID,
    amount: str,
    category: uuid.UUID | None,
    *,
    pending: bool = False,
    splits: tuple[tuple[uuid.UUID | None, str], ...] = (),
    **extra: object,
) -> uuid.UUID:
    tid = uuid.uuid4()
    async with scoped_session(f, hid, None, household_wide=True) as s:
        s.add(
            Transaction(
                id=tid,
                household_id=hid,
                account_id=account,
                source="manual",
                description_raw="Example",
                amount=D(amount),
                posted_date=DAY,
                category_id=category,
                is_pending=pending,
                **extra,
            )
        )
        await s.flush()
        for cat, part in splits:
            s.add(
                TransactionSplit(
                    id=uuid.uuid4(),
                    household_id=hid,
                    transaction_id=tid,
                    category_id=cat,
                    amount=D(part),
                )
            )
    return tid


def _service(f: Factory, hid: uuid.UUID, person: uuid.UUID | None) -> BudgetService:
    ctx = cast(RequestContext, SimpleNamespace(factory=f, ip=None))
    principal = Principal(uuid.uuid4(), uuid.uuid4(), hid, person, "owner", "a@example.test", None)
    return BudgetService(ctx, principal)


async def _status(f: Factory, hid: uuid.UUID, person: uuid.UUID | None, budget: uuid.UUID):  # type: ignore[no-untyped-def]
    async with scoped_session(f, hid, person) as s:
        return await budget_status(s, budget, DAY, DAY)


async def test_status_of_split_transfer_refund_pending_and_hidden(
    factory: Factory, household: uuid.UUID
) -> None:
    hid = household
    alex = await _person(factory, hid, "Alex")
    food = await _category(factory, hid, "Food")
    rent = await _category(factory, hid, "Rent")
    main = await _account(factory, hid, alex)
    hidden = await _account(factory, hid, alex, hidden=True)
    other_account = await _account(factory, hid, alex)
    await _txn(factory, hid, main, "-30.00", food, splits=((food, "-20.00"), (rent, "-10.00")))
    await _txn(factory, hid, main, "-40.00", food, is_transfer=True)
    await _txn(factory, hid, other_account, "40.00", food, is_transfer=True)
    await _txn(factory, hid, main, "5.00", food)  # a refund reduces spending
    await _txn(factory, hid, main, "-7.00", food, pending=True)
    await _txn(factory, hid, hidden, "-99.00", food)

    service = _service(factory, hid, alex)
    budget = await service.create(
        name="March",
        period="monthly",
        method="category",
        rollover=False,
        start_date=date(2026, 3, 15),
        currency=None,
        lines=[LineIn(food, D("100.00")), LineIn(rent, D("50.00"))],
    )
    status = await _status(factory, hid, alex, budget)
    assert status.currency == "USD" and status.period.start == MARCH
    by_category = {line.category_id: line for line in status.lines}
    # food: split part 20.00, refund 5.00 off, pending 7.00 on; transfers and hidden account out.
    assert by_category[food].actual == D("22.00")
    assert by_category[rent].actual == D("10.00")
    assert status.has_pending is True
    assert status.unbudgeted_spending == D("0")
    assert status.totals["spending"].planned == D("150.00")


async def test_summary_only_reader_sees_no_actuals_from_that_account(
    factory: Factory, household: uuid.UUID
) -> None:
    hid = household
    alex, sam = await _person(factory, hid, "Alex"), await _person(factory, hid, "Sam")
    food = await _category(factory, hid, "Food")
    summary = await _account(factory, hid, alex, visibility="summary_only")
    shared = await _account(factory, hid, alex, visibility="shared")
    await _txn(factory, hid, summary, "-60.00", food)
    await _txn(factory, hid, shared, "-5.00", food)
    budget = await _service(factory, hid, alex).create(
        name="March",
        period="monthly",
        method="category",
        rollover=False,
        start_date=MARCH,
        currency="USD",
        lines=[LineIn(food, D("100.00"))],
    )
    assert (await _status(factory, hid, alex, budget)).lines[0].actual == D("65.00")
    seen = await _status(factory, hid, sam, budget)
    assert seen.lines[0].actual == D("5.00")
    assert seen.hidden_detail_accounts == 1


async def test_two_currencies_are_never_summed(factory: Factory, household: uuid.UUID) -> None:
    hid = household
    alex = await _person(factory, hid, "Alex")
    food = await _category(factory, hid, "Food")
    usd = await _account(factory, hid, alex)
    eur = await _account(factory, hid, alex, currency="EUR")
    await _txn(factory, hid, usd, "-10.00", food)
    await _txn(factory, hid, eur, "-1000.00", food)
    service = _service(factory, hid, alex)
    async with scoped_session(factory, hid, alex) as s:
        assert await default_currency(s) == "EUR"  # tie: alphabetical
    with pytest.raises(ApiError, match="no account in that currency"):
        await service.create(
            name="Yen",
            period="monthly",
            method="category",
            rollover=False,
            start_date=MARCH,
            currency="JPY",
            lines=[],
        )
    budget = await service.create(
        name="March",
        period="monthly",
        method="category",
        rollover=False,
        start_date=MARCH,
        currency="USD",
        lines=[LineIn(food, D("100.00"))],
    )
    status = await _status(factory, hid, alex, budget)
    assert status.lines[0].actual == D("10.00")
    assert status.currencies == ("EUR", "USD")


async def test_writes_refuse_bad_input_and_audit_ids_only(
    factory: Factory, household: uuid.UUID
) -> None:
    hid = household
    alex = await _person(factory, hid, "Alex")
    food = await _category(factory, hid, "Food")
    xfer = await _category(factory, hid, "Moves", "transfer")
    await _account(factory, hid, alex)
    service = _service(factory, hid, alex)
    base = {
        "name": "March",
        "period": "monthly",
        "method": "category",
        "rollover": False,
        "start_date": MARCH,
        "currency": None,
    }
    with pytest.raises(ApiError, match="transfer or excluded"):
        await service.create(**base, lines=[LineIn(xfer, D("1.00"))])  # type: ignore[arg-type]
    with pytest.raises(ApiError, match="one per category"):
        await service.create(**base, lines=[LineIn(food, D("1")), LineIn(food, D("2"))])  # type: ignore[arg-type]
    with pytest.raises(ApiError, match="envelope"):
        await service.create(**{**base, "rollover": True}, lines=[])  # type: ignore[arg-type]
    with pytest.raises(ApiError, match="cents"):
        await service.create(**base, lines=[LineIn(food, D("1.005"))])  # type: ignore[arg-type]

    first = await service.create(**base, lines=[LineIn(food, D("100.00"))])  # type: ignore[arg-type]
    with pytest.raises(ApiError) as conflict:
        await service.create(**base, lines=[])  # type: ignore[arg-type]
    assert conflict.value.code == "conflict"
    await service.patch(first, name="Renamed", active=False)
    second = await service.create(**base, lines=[])  # type: ignore[arg-type]
    with pytest.raises(ApiError) as conflict:
        await service.patch(first, active=True)
    assert conflict.value.code == "conflict"
    with pytest.raises(ApiError) as missing:
        await service.patch(uuid.uuid4(), name="x")
    assert missing.value.code == "not_found"

    line = await service.set_line(
        second, food, amount=D("80.00"), alert_pct=D("0.9000"), effective="next_period", as_of=DAY
    )
    await service.set_line(
        second, food, amount=D("90.00"), alert_pct=None, effective="this_period", as_of=DAY
    )
    await service.archive_line(second, food, DAY)
    async with scoped_session(factory, hid, alex) as s:
        versions = (
            (
                await s.execute(
                    select(BudgetLineAmount)
                    .where(BudgetLineAmount.budget_line_id == line)
                    .order_by(BudgetLineAmount.effective_from)
                )
            )
            .scalars()
            .all()
        )
        row = (await s.execute(select(BudgetLine).where(BudgetLine.id == line))).scalar_one()
        audits = (
            await s.execute(select(AuditLog).where(AuditLog.action.like("budget.%")))
        ).scalars()
        details = {(a.action, str(a.detail)) for a in audits}
        renamed = (await s.get(Budget, first)).name  # type: ignore[union-attr]
    assert [(v.effective_from, v.amount) for v in versions] == [
        (MARCH, D("90.00")),
        (date(2026, 4, 1), D("80.00")),
    ]
    assert row.archived_from == date(2026, 4, 1) and row.alert_pct == D("0.9000")
    assert renamed == "Renamed"
    actions = {a for a, _ in details}
    assert {
        "budget.created",
        "budget.updated",
        "budget.line_set",
        "budget.line_archived",
    } <= actions
    text = " ".join(d for _, d in details)
    assert "Renamed" not in text and "90.00" not in text and "Food" not in text

    # Revived by setting it again; the current period keeps its plan after archiving.
    await service.set_line(
        second, food, amount=D("70.00"), alert_pct=None, effective="next_period", as_of=DAY
    )
    async with scoped_session(factory, hid, alex) as s:
        status = await budget_status(s, second, DAY, DAY)
        history = await budget_history(s, second, 3, date(2026, 4, 20))
    assert status.lines[0].planned == D("90.00")
    assert [p.lines[0].planned for p in history.periods] == [D("90.00"), D("70.00")]
    with pytest.raises(ApiError) as early:
        async with scoped_session(factory, hid, alex) as s:
            await budget_status(s, second, date(2026, 2, 1), DAY)
    assert early.value.code == "validation_error"
