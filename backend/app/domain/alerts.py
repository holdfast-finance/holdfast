"""Alert rules, candidates, dedupe and email text (ADR 0042; PHASE-5 contract section 4.4).

Pure and deterministic. ``now`` and ``as_of`` are always passed in; nothing here reads a clock.
Dedupe keys carry ids and dates only, never amounts or names.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal, get_args
from uuid import UUID

from app.domain.budgets import BudgetPeriod, LineStatus

if TYPE_CHECKING:
    # B3a (contract 7.2): only .day, .p10 and .p50 are read, so the import is for types only.
    from app.domain.forecast import ForecastPoint

AlertKind = Literal[
    "large_transaction",
    "new_merchant",
    "duplicate_charge",
    "recurring_price_increase",
    "budget_threshold",
    "budget_pace",
    "low_balance_forecast",
    "connection_needs_relink",
    "statement_needs_review",
]
Severity = Literal["info", "warning", "critical"]
EmailDetail = Literal["minimal", "full"]

ALERT_KINDS: tuple[AlertKind, ...] = get_args(AlertKind)

# alert_event CHECKs (contract 3.4).
DEDUPE_KEY_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9:._-]+$")
DEDUPE_KEY_MAX = 200
TITLE_MAX = 200
# alert_rule.cooldown_hours CHECK 1-720 (contract 3.4).
COOLDOWN_HOURS_MIN = 1
COOLDOWN_HOURS_MAX = 720
# Duplicate charges: |delta posted_date| <= 2 days (contract 4.4, "48 h on dates").
DUPLICATE_WINDOW = timedelta(days=2)
# recurring_price_increase factor default and range (contract 5.1). budget_pace uses the same
# range; its default is PLAN 8.5 (budgets.PACE_ALERT_FACTOR).
PRICE_FACTOR_DEFAULT = Decimal("1.10")
PACE_FACTOR_DEFAULT = Decimal("1.10")
FACTOR_MIN = Decimal("1.01")
FACTOR_MAX = Decimal("3.00")
# low_balance_forecast threshold default and window (contract 4.4, 5.1).
LOW_BALANCE_THRESHOLD_DEFAULT = Decimal("0.00")
LOW_BALANCE_WITHIN_DAYS = 30
# Cooldowns (contract 5.1).
LOW_BALANCE_COOLDOWN = timedelta(hours=72)
RELINK_COOLDOWN = timedelta(hours=24)
# Money params fit NUMERIC(14,2) (contract 2.1).
_MONEY_PLACES = 2
_MONEY_LIMIT = Decimal("1E12")
# Budget threshold of 100% is critical (contract 5.1).
_FULL = Decimal("1")
_ZERO = Decimal("0")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class RuleConfig:
    kind: AlertKind
    enabled: bool
    params: Mapping[str, Decimal]
    cooldown: timedelta | None  # None = one-shot per dedupe_key.


@dataclass(frozen=True, slots=True)
class RuleConfigRow:
    """One stored ``alert_rule`` row; params are the jsonb string values."""

    kind: AlertKind
    enabled: bool
    params: Mapping[str, str] = field(default_factory=dict)
    cooldown_hours: int | None = None


def _rule(
    kind: AlertKind,
    enabled: bool,
    params: Mapping[str, Decimal] | None = None,
    cooldown: timedelta | None = None,
) -> RuleConfig:
    return RuleConfig(kind, enabled, dict(params or {}), cooldown)


# The contract 5.1 table.
DEFAULTS: Mapping[AlertKind, RuleConfig] = {
    "large_transaction": _rule("large_transaction", False),
    "new_merchant": _rule("new_merchant", False),
    "duplicate_charge": _rule("duplicate_charge", True),
    "recurring_price_increase": _rule(
        "recurring_price_increase", True, {"factor": PRICE_FACTOR_DEFAULT}
    ),
    "budget_threshold": _rule("budget_threshold", True),
    "budget_pace": _rule("budget_pace", True, {"factor": PACE_FACTOR_DEFAULT}),
    "low_balance_forecast": _rule(
        "low_balance_forecast",
        True,
        {"threshold": LOW_BALANCE_THRESHOLD_DEFAULT},
        LOW_BALANCE_COOLDOWN,
    ),
    "connection_needs_relink": _rule("connection_needs_relink", True, None, RELINK_COOLDOWN),
    "statement_needs_review": _rule("statement_needs_review", True),
}

# Which params each kind accepts and how each is checked (contract 5.1).
_ParamCheck = Literal["positive_money", "money", "factor"]
_PARAMS: Mapping[AlertKind, Mapping[str, _ParamCheck]] = {
    "large_transaction": {"threshold": "positive_money"},
    "new_merchant": {"threshold": "positive_money"},
    "duplicate_charge": {},
    "recurring_price_increase": {"factor": "factor"},
    "budget_threshold": {},
    "budget_pace": {"factor": "factor"},
    "low_balance_forecast": {"threshold": "money"},
    "connection_needs_relink": {},
    "statement_needs_review": {},
}
# Kinds that cannot be enabled without a threshold (contract 5.1).
_THRESHOLD_REQUIRED: frozenset[AlertKind] = frozenset({"large_transaction", "new_merchant"})


def _decimal(name: str, raw: str) -> Decimal:
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        raise ValueError(f"{name} must be a decimal string") from None
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _check(name: str, check: _ParamCheck, raw: str) -> Decimal:
    value = _decimal(name, raw)
    if check == "factor":
        if not FACTOR_MIN <= value <= FACTOR_MAX:
            raise ValueError(f"{name} must be between {FACTOR_MIN} and {FACTOR_MAX}")
        return value
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -_MONEY_PLACES:
        raise ValueError(f"{name} has more than {_MONEY_PLACES} decimal places")
    if abs(value) >= _MONEY_LIMIT:
        raise ValueError(f"{name} is out of range")
    if check == "positive_money" and value <= _ZERO:
        raise ValueError(f"{name} must be greater than zero")
    return value


def validate_params(kind: AlertKind, raw: Mapping[str, str]) -> Mapping[str, Decimal]:
    """Parse one kind's string params; any unknown key or bad value raises ValueError.

    ``low_balance_forecast`` also accepts an optional ``currency`` (contract 5.1). It is checked
    here but not returned, since params are Decimals; the service reads it from the row.
    """
    if kind not in _PARAMS:
        raise ValueError("unknown alert kind")
    allowed = _PARAMS[kind]
    out: dict[str, Decimal] = {}
    for name, value in raw.items():
        if kind == "low_balance_forecast" and name == "currency":
            if not isinstance(value, str) or not _CURRENCY_RE.match(value):
                raise ValueError("currency must be a three-letter ISO code")
            continue
        if name not in allowed:
            raise ValueError(f"unknown param {name!r} for {kind}")
        out[name] = _check(name, allowed[name], value)
    return out


def resolve(kind: AlertKind, stored: RuleConfigRow | None) -> RuleConfig:
    """The stored row over the kind's default; a missing row is the default (ADR 0042)."""
    default = DEFAULTS[kind]
    if stored is None:
        return default
    if stored.kind != kind:
        raise ValueError("stored rule is for another kind")
    params = {**default.params, **validate_params(kind, stored.params)}
    if stored.enabled and kind in _THRESHOLD_REQUIRED and "threshold" not in params:
        raise ValueError(f"{kind} needs a threshold to be enabled")
    cooldown = default.cooldown
    if stored.cooldown_hours is not None:
        if not COOLDOWN_HOURS_MIN <= stored.cooldown_hours <= COOLDOWN_HOURS_MAX:
            raise ValueError(
                f"cooldown_hours must be between {COOLDOWN_HOURS_MIN} and {COOLDOWN_HOURS_MAX}"
            )
        cooldown = timedelta(hours=stored.cooldown_hours)
    return RuleConfig(kind, stored.enabled, params, cooldown)


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: AlertKind
    dedupe_key: str
    account_id: UUID | None
    severity: Severity
    title: str
    facts: Mapping[str, str]

    def __post_init__(self) -> None:
        if not (
            0 < len(self.dedupe_key) <= DEDUPE_KEY_MAX
            and DEDUPE_KEY_RE.match(self.dedupe_key)
            and self.dedupe_key.startswith(f"{self.kind}:")
        ):
            raise ValueError("dedupe_key does not match the alert_event CHECK")
        if not 0 < len(self.title) <= TITLE_MAX:
            raise ValueError("title must be 1-200 characters")


@dataclass(frozen=True, slots=True)
class TxnFact:
    id: UUID
    account_id: UUID
    posted_date: date
    amount: Decimal
    merchant_key: str | None
    currency: str


@dataclass(frozen=True, slots=True)
class SeriesFact:
    series_id: UUID
    account_id: UUID | None
    tier: Literal["bill", "possible"]
    typical_amount: Decimal
    currency: str
    latest_member_id: UUID | None
    latest_date: date | None
    latest_amount: Decimal | None


@dataclass(frozen=True, slots=True)
class ConnFact:
    connection_id: UUID
    status: str


@dataclass(frozen=True, slots=True)
class RunFact:
    run_id: UUID
    account_id: UUID | None
    reconcile_status: str


def _txn_facts(t: TxnFact) -> dict[str, str]:
    return {
        "transaction_id": str(t.id),
        "posted_date": t.posted_date.isoformat(),
        "amount": str(t.amount),
        "currency": t.currency,
    }


def _ordered(txns: Sequence[TxnFact]) -> list[TxnFact]:
    return sorted(txns, key=lambda t: (t.posted_date, str(t.id)))


def large_transactions(txns: Sequence[TxnFact], threshold: Decimal) -> list[Candidate]:
    """Outflows with |amount| >= threshold. Key ``large_transaction:<txn id>``."""
    return [
        Candidate(
            "large_transaction",
            f"large_transaction:{t.id}",
            t.account_id,
            "warning",
            "Large transaction",
            _txn_facts(t),
        )
        for t in _ordered(txns)
        if t.amount < _ZERO and -t.amount >= threshold
    ]


def new_merchants(
    txns: Sequence[TxnFact], known_keys: frozenset[str], threshold: Decimal
) -> list[Candidate]:
    """The first outflow at a merchant not in ``known_keys`` with |amount| >= threshold.

    Key ``new_merchant:<txn id>``. Later charges at the same new merchant in one batch do not fire.
    """
    seen: set[str] = set()
    out: list[Candidate] = []
    for t in _ordered(txns):
        key = t.merchant_key
        if key is None or key in known_keys or key in seen:
            continue
        if t.amount < _ZERO and -t.amount >= threshold:
            seen.add(key)
            out.append(
                Candidate(
                    "new_merchant",
                    f"new_merchant:{t.id}",
                    t.account_id,
                    "info",
                    "Charge at a new merchant",
                    {**_txn_facts(t), "merchant_key": key},
                )
            )
    return out


def duplicate_charges(txns: Sequence[TxnFact], recent: Sequence[TxnFact]) -> list[Candidate]:
    """Pairs with at least one member in ``txns`` and the other in ``txns`` or ``recent``.

    Same account, currency, merchant_key and amount, both outflows, |delta posted_date| <= 2 days.
    Key ``duplicate_charge:<lower id>:<higher id>``.
    """
    pool = {t.id: t for t in (*recent, *txns)}
    found: dict[str, Candidate] = {}
    for a in txns:
        if a.amount >= _ZERO or a.merchant_key is None:
            continue
        for b in pool.values():
            if (
                b.id == a.id
                or b.account_id != a.account_id
                or b.merchant_key != a.merchant_key
                or b.amount != a.amount
                or b.currency != a.currency
                or abs(b.posted_date - a.posted_date) > DUPLICATE_WINDOW
            ):
                continue
            low, high = sorted((a, b), key=lambda t: str(t.id))
            key = f"duplicate_charge:{low.id}:{high.id}"
            found[key] = Candidate(
                "duplicate_charge",
                key,
                a.account_id,
                "warning",
                "Possible duplicate charge",
                {
                    "first_transaction_id": str(low.id),
                    "second_transaction_id": str(high.id),
                    "first_posted_date": low.posted_date.isoformat(),
                    "second_posted_date": high.posted_date.isoformat(),
                    "amount": str(a.amount),
                    "currency": a.currency,
                    "merchant_key": a.merchant_key,
                },
            )
    return [found[k] for k in sorted(found)]


def price_increases(series: Sequence[SeriesFact], factor: Decimal) -> list[Candidate]:
    """|latest member amount| > |typical_amount| x factor, for tier bill.

    Key ``recurring_price_increase:<series_id>:<member_id>``.
    """
    out: list[Candidate] = []
    for s in sorted(series, key=lambda s: str(s.series_id)):
        if s.tier != "bill" or s.latest_member_id is None or s.latest_amount is None:
            continue
        if abs(s.latest_amount) <= abs(s.typical_amount) * factor:
            continue
        facts = {
            "series_id": str(s.series_id),
            "member_id": str(s.latest_member_id),
            "typical_amount": str(s.typical_amount),
            "latest_amount": str(s.latest_amount),
            "currency": s.currency,
        }
        if s.latest_date is not None:
            facts["latest_date"] = s.latest_date.isoformat()
        out.append(
            Candidate(
                "recurring_price_increase",
                f"recurring_price_increase:{s.series_id}:{s.latest_member_id}",
                s.account_id,
                "info",
                "A recurring bill went up",
                facts,
            )
        )
    return out


def _pct_token(pct: Decimal) -> str:
    """A stable text form for a threshold: 0.80 and 0.8 give the same key."""
    return format(pct.normalize(), "f")


def budget_alerts(
    budget_id: UUID, period: BudgetPeriod, statuses: Sequence[LineStatus], pace_factor: Decimal
) -> list[Candidate]:
    """Threshold key ``budget_threshold:<line_id>:<period.start>:<pct>`` per crossed threshold.

    Pace key ``budget_pace:<line_id>:<period.start>``. Pace fires when the line is ``over_pace``
    (the first-half window from budgets.line_status) and its projection beats available x factor.
    """
    start = period.start.isoformat()
    out: list[Candidate] = []
    for s in sorted(statuses, key=lambda s: str(s.line_id)):
        base = {
            "budget_id": str(budget_id),
            "line_id": str(s.line_id),
            "category_id": str(s.category_id),
            "period_start": start,
            "period_end": period.end.isoformat(),
            "available": str(s.available),
            "actual": str(s.actual),
        }
        for pct in sorted(set(s.crossed)):
            token = _pct_token(pct)
            full = pct >= _FULL
            out.append(
                Candidate(
                    "budget_threshold",
                    f"budget_threshold:{s.line_id}:{start}:{token}",
                    None,
                    "critical" if full else "warning",
                    "Budget line is fully spent"
                    if full
                    else f"Budget line reached {_pct_token(pct * 100)}%",
                    {**base, "threshold": token},
                )
            )
        if (
            s.kind != "income"
            and s.pace == "over_pace"
            and s.projected is not None
            and s.projected > s.available * pace_factor
        ):
            out.append(
                Candidate(
                    "budget_pace",
                    f"budget_pace:{s.line_id}:{start}",
                    None,
                    "info",
                    "Spending is ahead of budget pace",
                    {**base, "projected": str(s.projected)},
                )
            )
    return out


def low_balance(
    currency: str,
    points: Sequence[ForecastPoint],
    threshold: Decimal,
    as_of: date,
    within_days: int = LOW_BALANCE_WITHIN_DAYS,
) -> Candidate | None:
    """Fires when any p10 (or p50 without bands) < threshold in (as_of, as_of + within_days].

    Key ``low_balance_forecast:<currency>``. Facts name the earliest breaching day.
    """
    last = as_of + timedelta(days=within_days)
    for p in sorted(points, key=lambda p: p.day):
        if not as_of < p.day <= last:
            continue
        value = p.p10 if p.p10 is not None else p.p50
        if value < threshold:
            return Candidate(
                "low_balance_forecast",
                f"low_balance_forecast:{currency}",
                None,
                "critical",
                f"Balance may fall below your threshold within {within_days} days",
                {
                    "currency": currency,
                    "day": p.day.isoformat(),
                    "balance": str(value),
                    "threshold": str(threshold),
                },
            )
    return None


def connection_alerts(conns: Sequence[ConnFact]) -> list[Candidate]:
    """Connections with status ``needs_relink``. Key ``connection_needs_relink:<id>``."""
    return [
        Candidate(
            "connection_needs_relink",
            f"connection_needs_relink:{c.connection_id}",
            None,
            "warning",
            "A bank connection needs to be relinked",
            {"connection_id": str(c.connection_id)},
        )
        for c in sorted(conns, key=lambda c: str(c.connection_id))
        if c.status == "needs_relink"
    ]


def statement_alerts(runs: Sequence[RunFact]) -> list[Candidate]:
    """Import runs with reconcile_status ``needs_review``. Key ``statement_needs_review:<id>``."""
    return [
        Candidate(
            "statement_needs_review",
            f"statement_needs_review:{r.run_id}",
            r.account_id,
            "info",
            "A statement needs review",
            {"run_id": str(r.run_id)},
        )
        for r in sorted(runs, key=lambda r: str(r.run_id))
        if r.reconcile_status == "needs_review"
    ]


def due(
    candidates: Sequence[Candidate],
    last_fired: Mapping[tuple[AlertKind, str], datetime],
    configs: Mapping[AlertKind, RuleConfig],
    now: datetime,
) -> list[Candidate]:
    """Drops disabled kinds, one-shot keys already fired, and keys fired within their cooldown.

    A kind missing from ``configs`` uses its default. Repeats of one key in a batch fire once.
    """
    out: list[Candidate] = []
    taken: set[tuple[AlertKind, str]] = set()
    for c in candidates:
        ident = (c.kind, c.dedupe_key)
        config = configs.get(c.kind, DEFAULTS[c.kind])
        if not config.enabled or ident in taken:
            continue
        fired = last_fired.get(ident)
        if fired is not None and (config.cooldown is None or now - fired < config.cooldown):
            continue
        taken.add(ident)
        out.append(c)
    return out


def email_body(events: Sequence[Candidate], detail: EmailDetail, app_url: str) -> tuple[str, str]:
    """(subject, text). minimal: the count and the URL only. full: titles, never facts.

    ADR 0042 point 4: no amounts, merchants, account names or masks leave in minimal mode.
    """
    count = len(events)
    if count == 0:
        raise ValueError("no events to send")
    noun = "alert" if count == 1 else "alerts"
    subject = f"Holdfast: {count} new {noun}"
    lead = f"You have {count} new {noun} in Holdfast."
    if detail == "minimal":
        return subject, f"{lead}\n\nOpen Holdfast: {app_url}\n"
    if detail != "full":
        raise ValueError("detail must be minimal or full")
    titles = "\n".join(f"- {e.title}" for e in events)
    return subject, f"{lead}\n\n{titles}\n\nOpen Holdfast: {app_url}\n"
