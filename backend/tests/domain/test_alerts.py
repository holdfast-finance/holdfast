"""Phase 5 alert domain (contract 4.4, ADR 0042) with synthetic ids and amounts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import get_args
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.domain.alerts import (
    ALERT_KINDS,
    DEDUPE_KEY_RE,
    DEFAULTS,
    AlertKind,
    Candidate,
    ConnFact,
    RuleConfig,
    RuleConfigRow,
    RunFact,
    SeriesFact,
    TxnFact,
    budget_alerts,
    connection_alerts,
    due,
    duplicate_charges,
    email_body,
    large_transactions,
    low_balance,
    new_merchants,
    price_increases,
    resolve,
    statement_alerts,
    validate_params,
)
from app.domain.budgets import BudgetPeriod, LineStatus


# Stand-in for app.domain.forecast.ForecastPoint (B3a). Switch to the real type once B3a merges.
@dataclass(frozen=True, slots=True)
class ForecastPoint:
    day: date
    p10: Decimal | None
    p50: Decimal
    p90: Decimal | None


ACCOUNT = UUID(int=1)
OTHER_ACCOUNT = UUID(int=2)
AS_OF = date(2026, 3, 10)
NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
PERIOD = BudgetPeriod(date(2026, 3, 1), date(2026, 3, 31))
CHECK_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9:._-]+$")


def txn(
    n: int,
    amount: str,
    day: date = AS_OF,
    merchant: str | None = "coffee_shop",
    account: UUID = ACCOUNT,
) -> TxnFact:
    return TxnFact(UUID(int=100 + n), account, day, Decimal(amount), merchant, "USD")


def line(n: int, **kw: object) -> LineStatus:
    values: dict[str, object] = {
        "line_id": UUID(int=500 + n),
        "category_id": UUID(int=600 + n),
        "kind": "spending",
        "planned": Decimal("100.00"),
        "carry_in": Decimal("0"),
        "available": Decimal("100.00"),
        "actual": Decimal("10.00"),
        "remaining": Decimal("90.00"),
        "pct": Decimal("0.1"),
        "projected": Decimal("31.00"),
        "pace": "on_track",
        "alert_pct": Decimal("0.80"),
        "crossed": (),
    }
    values.update(kw)
    return LineStatus(**values)  # type: ignore[arg-type]


def assert_key_ok(c: Candidate) -> None:
    assert 1 <= len(c.dedupe_key) <= 200
    assert CHECK_RE.match(c.dedupe_key)
    assert c.dedupe_key.startswith(c.kind + ":")
    assert 1 <= len(c.title) <= 200
    assert all(isinstance(v, str) for v in c.facts.values())


def one_of_each() -> list[Candidate]:
    """One candidate of every kind, built through the public functions."""
    big = txn(1, "-900.00", merchant="new_store")
    dup = txn(2, "-4.50")
    out: list[Candidate] = []
    out += large_transactions([big], Decimal("500"))
    out += new_merchants([big], frozenset({"coffee_shop"}), Decimal("1"))
    out += duplicate_charges([dup], [txn(3, "-4.50", AS_OF - timedelta(days=1))])
    out += price_increases(
        [
            SeriesFact(
                UUID(int=700),
                ACCOUNT,
                "bill",
                Decimal("-10.00"),
                "USD",
                UUID(int=701),
                AS_OF,
                Decimal("-12.00"),
            )
        ],
        Decimal("1.10"),
    )
    out += budget_alerts(
        UUID(int=800),
        PERIOD,
        [
            line(1, crossed=(Decimal("0.80"), Decimal("1"))),
            line(2, pace="over_pace", projected=Decimal("150.00")),
        ],
        Decimal("1.10"),
    )
    low = low_balance(
        "USD",
        [ForecastPoint(AS_OF + timedelta(days=5), Decimal("-1.00"), Decimal("50.00"), None)],
        Decimal("0.00"),
        AS_OF,
    )
    assert low is not None
    out.append(low)
    out += connection_alerts([ConnFact(UUID(int=900), "needs_relink")])
    out += statement_alerts([RunFact(UUID(int=950), ACCOUNT, "needs_review")])
    return out


# --- rules -------------------------------------------------------------------------------------


def test_defaults_cover_every_kind_per_table() -> None:
    assert set(DEFAULTS) == set(get_args(AlertKind)) == set(ALERT_KINDS)
    assert len(ALERT_KINDS) == 9
    assert [k for k, c in DEFAULTS.items() if not c.enabled] == [
        "large_transaction",
        "new_merchant",
    ]
    assert DEFAULTS["low_balance_forecast"].cooldown == timedelta(hours=72)
    assert DEFAULTS["connection_needs_relink"].cooldown == timedelta(hours=24)
    one_shot = {k for k, c in DEFAULTS.items() if c.cooldown is None}
    assert one_shot == set(ALERT_KINDS) - {"low_balance_forecast", "connection_needs_relink"}
    assert DEFAULTS["recurring_price_increase"].params == {"factor": Decimal("1.10")}
    assert DEFAULTS["budget_pace"].params == {"factor": Decimal("1.10")}
    assert DEFAULTS["low_balance_forecast"].params == {"threshold": Decimal("0.00")}
    for kind, config in DEFAULTS.items():
        assert config.kind == kind
        assert all(isinstance(v, Decimal) for v in config.params.values())


def test_validate_params_accepts_good_input() -> None:
    assert validate_params("large_transaction", {"threshold": "250.00"}) == {
        "threshold": Decimal("250.00")
    }
    assert validate_params("recurring_price_increase", {"factor": "1.01"}) == {
        "factor": Decimal("1.01")
    }
    assert validate_params("recurring_price_increase", {"factor": "3.00"}) == {
        "factor": Decimal("3.00")
    }
    assert validate_params("low_balance_forecast", {"threshold": "-50", "currency": "EUR"}) == {
        "threshold": Decimal("-50")
    }
    assert validate_params("duplicate_charge", {}) == {}


@pytest.mark.parametrize(
    ("kind", "raw"),
    [
        ("large_transaction", {"threshold": "0"}),
        ("large_transaction", {"threshold": "-5"}),
        ("large_transaction", {"threshold": "1.001"}),
        ("large_transaction", {"threshold": "abc"}),
        ("large_transaction", {"threshold": "NaN"}),
        ("large_transaction", {"threshold": "Infinity"}),
        ("large_transaction", {"threshold": "1E12"}),
        ("new_merchant", {"threshold": ""}),
        ("recurring_price_increase", {"factor": "1.00"}),
        ("recurring_price_increase", {"factor": "3.01"}),
        ("budget_pace", {"factor": "0.5"}),
        ("duplicate_charge", {"threshold": "1"}),
        ("low_balance_forecast", {"currency": "usd"}),
        ("low_balance_forecast", {"factor": "1.5"}),
    ],
)
def test_validate_params_rejects_bad_input(kind: AlertKind, raw: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        validate_params(kind, raw)


def test_resolve_merges_row_over_default() -> None:
    assert resolve("duplicate_charge", None) is DEFAULTS["duplicate_charge"]
    got = resolve(
        "low_balance_forecast",
        RuleConfigRow("low_balance_forecast", True, {"threshold": "100.00"}, 12),
    )
    assert got == RuleConfig(
        "low_balance_forecast", True, {"threshold": Decimal("100.00")}, timedelta(hours=12)
    )
    keep = resolve("recurring_price_increase", RuleConfigRow("recurring_price_increase", False))
    assert keep.params == {"factor": Decimal("1.10")}
    assert keep.cooldown is None
    assert not keep.enabled


def test_resolve_rejects_bad_rows() -> None:
    with pytest.raises(ValueError):
        resolve("large_transaction", RuleConfigRow("large_transaction", True))
    assert not resolve("large_transaction", RuleConfigRow("large_transaction", False)).enabled
    for hours in (0, 721):
        with pytest.raises(ValueError):
            resolve("budget_pace", RuleConfigRow("budget_pace", True, {}, hours))
    assert resolve("budget_pace", RuleConfigRow("budget_pace", True, {}, 720)).cooldown == (
        timedelta(hours=720)
    )
    with pytest.raises(ValueError):
        resolve("budget_pace", RuleConfigRow("duplicate_charge", True))


# --- one test per kind -------------------------------------------------------------------------


def test_large_transaction() -> None:
    got = large_transactions(
        [txn(1, "-500.00"), txn(2, "-499.99"), txn(3, "900.00")], Decimal("500.00")
    )
    assert [c.dedupe_key for c in got] == [f"large_transaction:{UUID(int=101)}"]
    assert got[0].severity == "warning"
    assert got[0].account_id == ACCOUNT
    assert got[0].facts["amount"] == "-500.00"


def test_new_merchant() -> None:
    got = new_merchants(
        [
            txn(1, "-20.00", merchant="known"),
            txn(2, "-20.00", merchant="fresh", day=AS_OF),
            txn(3, "-20.00", merchant="fresh", day=AS_OF - timedelta(days=1)),
            txn(4, "-1.00", merchant="tiny"),
            txn(5, "-20.00", merchant=None),
            txn(6, "20.00", merchant="refund"),
        ],
        frozenset({"known"}),
        Decimal("5.00"),
    )
    assert [c.dedupe_key for c in got] == [f"new_merchant:{UUID(int=103)}"]
    assert got[0].severity == "info"


def test_duplicate_charge() -> None:
    a = txn(1, "-4.50", AS_OF)
    b = txn(2, "-4.50", AS_OF - timedelta(days=2))
    too_old = txn(3, "-4.50", AS_OF - timedelta(days=3))
    other_amount = txn(4, "-4.51", AS_OF)
    other_account = txn(5, "-4.50", AS_OF, account=OTHER_ACCOUNT)
    inflow = txn(6, "4.50", AS_OF)
    got = duplicate_charges([a], [b, too_old, other_amount, other_account, inflow])
    assert [c.dedupe_key for c in got] == [f"duplicate_charge:{UUID(int=101)}:{UUID(int=102)}"]
    assert got[0].severity == "warning"
    # Both sides new, either order: one pair, lower id first.
    assert [c.dedupe_key for c in duplicate_charges([b, a], [])] == [got[0].dedupe_key]
    assert duplicate_charges([inflow, txn(7, "4.50")], []) == []


def test_recurring_price_increase() -> None:
    def series(n: int, tier: str, latest: str | None) -> SeriesFact:
        return SeriesFact(
            UUID(int=700 + n),
            ACCOUNT,
            tier,  # type: ignore[arg-type]
            Decimal("-10.00"),
            "USD",
            UUID(int=750 + n) if latest else None,
            AS_OF,
            Decimal(latest) if latest else None,
        )

    got = price_increases(
        [
            series(1, "bill", "-11.01"),
            series(2, "bill", "-11.00"),
            series(3, "possible", "-50.00"),
            series(4, "bill", None),
        ],
        Decimal("1.10"),
    )
    assert [c.dedupe_key for c in got] == [
        f"recurring_price_increase:{UUID(int=701)}:{UUID(int=751)}"
    ]
    assert got[0].severity == "info"


def test_budget_threshold() -> None:
    got = budget_alerts(
        UUID(int=800),
        PERIOD,
        [line(1, crossed=(Decimal("1.0"), Decimal("0.80"))), line(2, kind="income")],
        Decimal("1.10"),
    )
    lid = UUID(int=501)
    assert [(c.dedupe_key, c.severity) for c in got] == [
        (f"budget_threshold:{lid}:2026-03-01:0.8", "warning"),
        (f"budget_threshold:{lid}:2026-03-01:1", "critical"),
    ]
    assert got[0].title == "Budget line reached 80%"
    assert all(c.account_id is None for c in got)


def test_budget_pace() -> None:
    lines = [
        line(1, pace="over_pace", projected=Decimal("120.00")),
        line(2, pace="over_pace", projected=Decimal("110.00")),
        line(3, pace="on_track", projected=Decimal("200.00")),
        line(4, pace="over", projected=Decimal("200.00")),
    ]
    got = budget_alerts(UUID(int=800), PERIOD, lines, Decimal("1.10"))
    assert [c.dedupe_key for c in got] == [f"budget_pace:{UUID(int=501)}:2026-03-01"]
    assert got[0].severity == "info"
    # A higher factor is stricter.
    assert budget_alerts(UUID(int=800), PERIOD, lines, Decimal("1.50")) == []


def test_low_balance_forecast() -> None:
    def pt(days: int, p10: str | None, p50: str) -> ForecastPoint:
        return ForecastPoint(
            AS_OF + timedelta(days=days), Decimal(p10) if p10 else None, Decimal(p50), None
        )

    hit = low_balance(
        "USD", [pt(40, "-5", "1"), pt(10, "-0.01", "80"), pt(3, "1", "9")], Decimal("0.00"), AS_OF
    )
    assert hit is not None
    assert hit.dedupe_key == "low_balance_forecast:USD"
    assert hit.severity == "critical"
    assert hit.facts["day"] == (AS_OF + timedelta(days=10)).isoformat()
    # No bands: p50 decides.
    assert low_balance("USD", [pt(5, None, "-1")], Decimal("0"), AS_OF) is not None
    assert low_balance("USD", [pt(5, None, "0")], Decimal("0"), AS_OF) is None
    # Outside the window, or on as_of itself: nothing.
    assert low_balance("USD", [pt(31, "-5", "-5"), pt(0, "-5", "-5")], Decimal("0"), AS_OF) is None
    assert low_balance("USD", [pt(31, "-5", "-5")], Decimal("0"), AS_OF, within_days=31)


def test_connection_needs_relink() -> None:
    got = connection_alerts(
        [ConnFact(UUID(int=900), "needs_relink"), ConnFact(UUID(int=901), "active")]
    )
    assert [c.dedupe_key for c in got] == [f"connection_needs_relink:{UUID(int=900)}"]
    assert got[0].severity == "warning"


def test_statement_needs_review() -> None:
    got = statement_alerts(
        [
            RunFact(UUID(int=950), ACCOUNT, "needs_review"),
            RunFact(UUID(int=951), None, "reconciled"),
        ]
    )
    assert [c.dedupe_key for c in got] == [f"statement_needs_review:{UUID(int=950)}"]
    assert got[0].severity == "info"
    assert got[0].account_id == ACCOUNT


# --- dedupe keys -------------------------------------------------------------------------------


def test_every_kind_yields_check_safe_keys_without_amounts() -> None:
    candidates = one_of_each()
    assert {c.kind for c in candidates} == set(ALERT_KINDS)
    for c in candidates:
        assert_key_ok(c)
        assert DEDUPE_KEY_RE.match(c.dedupe_key)
        assert "4.50" not in c.dedupe_key


@given(
    ids=st.lists(st.uuids(), min_size=2, max_size=2, unique=True),
    cents=st.integers(min_value=1, max_value=10**12),
    gap=st.integers(min_value=0, max_value=2),
)
def test_duplicate_keys_are_order_free_and_check_safe(
    ids: list[UUID], cents: int, gap: int
) -> None:
    amount = -Decimal(cents) / 100
    a = TxnFact(ids[0], ACCOUNT, AS_OF, amount, "m", "USD")
    b = TxnFact(ids[1], ACCOUNT, AS_OF - timedelta(days=gap), amount, "m", "USD")
    one = duplicate_charges([a], [b])
    two = duplicate_charges([b, a], [])
    assert one == two
    assert len(one) == 1
    assert_key_ok(one[0])
    # The key carries the transaction ids; a UUID like ...-5e3a... would match "-5".
    key = one[0].dedupe_key
    for i in ids:
        key = key.replace(str(i), "")
    assert str(amount) not in key


@pytest.mark.parametrize(
    "key",
    ["", "duplicate_charge:", "duplicate_charge:a b", "duplicate_charge:$5", "new_merchant:x" * 50],
)
def test_candidate_rejects_bad_keys(key: str) -> None:
    with pytest.raises(ValueError):
        Candidate("duplicate_charge", key, None, "info", "t", {})


def test_candidate_rejects_bad_titles() -> None:
    for title in ("", "x" * 201):
        with pytest.raises(ValueError):
            Candidate("duplicate_charge", "duplicate_charge:1", None, "info", title, {})


# --- due ---------------------------------------------------------------------------------------


def cand(kind: AlertKind, key: str) -> Candidate:
    return Candidate(kind, f"{kind}:{key}", None, "info", "t", {})


def test_due_drops_disabled_kinds() -> None:
    c = cand("large_transaction", "1")
    assert due([c], {}, {}, NOW) == []
    enabled = RuleConfig("large_transaction", True, {"threshold": Decimal("1")}, None)
    assert due([c], {}, {"large_transaction": enabled}, NOW) == [c]


def test_due_one_shot_never_refires() -> None:
    c = cand("duplicate_charge", "1:2")
    assert due([c], {}, {}, NOW) == [c]
    fired = {("duplicate_charge", c.dedupe_key): NOW - timedelta(days=3650)}
    assert due([c], fired, {}, NOW) == []
    # A different key of the same kind is still due.
    d = cand("duplicate_charge", "1:3")
    assert due([c, d], fired, {}, NOW) == [d]


def test_due_honours_cooldown() -> None:
    c = cand("low_balance_forecast", "USD")
    ident = ("low_balance_forecast", c.dedupe_key)
    assert due([c], {ident: NOW - timedelta(hours=71, minutes=59)}, {}, NOW) == []
    assert due([c], {ident: NOW - timedelta(hours=72)}, {}, NOW) == [c]
    short = RuleConfig("low_balance_forecast", True, {}, timedelta(hours=1))
    assert due([c], {ident: NOW - timedelta(hours=2)}, {"low_balance_forecast": short}, NOW) == [c]
    r = cand("connection_needs_relink", "9")
    rid = ("connection_needs_relink", r.dedupe_key)
    assert due([r], {rid: NOW - timedelta(hours=23)}, {}, NOW) == []
    assert due([r], {rid: NOW - timedelta(hours=25)}, {}, NOW) == [r]


def test_due_fires_a_repeated_key_once() -> None:
    c = cand("statement_needs_review", "1")
    assert due([c, c], {}, {}, NOW) == [c]


# --- email -------------------------------------------------------------------------------------

APP_URL = "https://holdfast.example/app"


def tokens(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9.:_-]+", text))


def test_email_minimal_has_only_the_count_and_url() -> None:
    events = one_of_each()
    subject, body = email_body(events, "minimal", APP_URL)
    text = subject + body
    assert APP_URL in body
    assert set(re.findall(r"\d+", text)) == {str(len(events))}
    for e in events:
        assert e.title not in text
        assert not tokens(text) & set(e.facts.values())


def test_email_full_has_titles_never_facts() -> None:
    events = one_of_each()
    _subject, body = email_body(events, "full", APP_URL)
    assert APP_URL in body
    for e in events:
        assert e.title in body
        assert not tokens(body) & set(e.facts.values()), e.kind
    assert str(ACCOUNT) not in body


def test_email_singular_and_empty() -> None:
    subject, body = email_body([cand("duplicate_charge", "1:2")], "minimal", APP_URL)
    assert subject == "Holdfast: 1 new alert"
    assert "1 new alert in" in body
    with pytest.raises(ValueError):
        email_body([], "minimal", APP_URL)
