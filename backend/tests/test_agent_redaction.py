"""guardrails.redact(): SSNs, account and routing numbers, emails and phones never leave."""

from __future__ import annotations

import random

from hypothesis import given, settings
from hypothesis import strategies as st

from app.agent.guardrails import redact, redact_payload


def _digits(n: int) -> st.SearchStrategy[str]:
    return st.text(alphabet="0123456789", min_size=n, max_size=n)


# Surrounding text has no digits, so it cannot extend a generated number.
_WORDS = st.text(alphabet="abcdefghij ,;:!?\n", max_size=20)

_ssn = st.tuples(_digits(3), _digits(2), _digits(4), st.sampled_from(["-", " "])).map(
    lambda t: f"{t[0]}{t[3]}{t[1]}{t[3]}{t[2]}"
)
_account = st.integers(8, 19).flatmap(_digits)
_routing = _digits(9)
_email = st.tuples(
    st.text(alphabet="abcdefghij0123456789._", min_size=1, max_size=10),
    st.text(alphabet="abcdefghij", min_size=1, max_size=8),
    st.sampled_from(["com", "org", "net", "io"]),
).map(lambda t: f"{t[0]}@{t[1]}.{t[2]}")
_phone = st.tuples(
    _digits(3),
    _digits(3),
    _digits(4),
    st.sampled_from(["{a}-{b}-{c}", "({a}) {b}-{c}", "{a}.{b}.{c}"]),
).map(lambda t: t[3].format(a=t[0], b=t[1], c=t[2]))


@given(_WORDS, _ssn, _WORDS)
def test_ssn_never_survives(pre: str, ssn: str, post: str) -> None:
    out = redact(f"{pre} {ssn} {post}")
    assert ssn not in out
    assert "[SSN]" in out
    digits = ssn.replace("-", "").replace(" ", "")
    assert digits not in out.replace("-", "").replace(" ", "")


@given(_WORDS, _account, _WORDS)
def test_account_keeps_last_four_only(pre: str, number: str, post: str) -> None:
    out = redact(f"{pre} {number} {post}")
    assert number not in out
    assert f"****{number[-4:]}" in out
    assert out.replace(f"****{number[-4:]}", "").count(number[:-4]) == 0


_SSN_WORDS = [
    "ssn",
    "SSN",
    "Social Security",
    "social security number",
    "Tax ID",
    "taxpayer id",
    "TIN",
    "itin",
]


@given(_WORDS, st.sampled_from(_SSN_WORDS), st.sampled_from(["", " ", ": ", " is "]), _routing)
def test_bare_ssn_after_word_keeps_nothing(pre: str, word: str, gap: str, number: str) -> None:
    out = redact(f"{pre} {word}{gap}{number} end")
    assert "[SSN]" in out
    assert not any(ch.isdigit() for ch in out)


@given(
    _WORDS,
    st.lists(_digits(4), min_size=2, max_size=5).flatmap(
        lambda g: st.just(g) if sum(map(len, g)) >= 8 else st.nothing()
    ),
    _WORDS,
)
def test_dotted_account_keeps_last_four(pre: str, groups: list[str], post: str) -> None:
    out = redact(f"{pre} {'.'.join(groups)} {post}")
    assert f"****{groups[-1]}" in out
    assert out.replace(f"****{groups[-1]}", "").count(".".join(groups[:-1])) == 0
    assert "." not in out.replace(" ", "")


@given(_WORDS, _digits(4), _digits(2), _WORDS)
def test_two_decimal_amount_unchanged(pre: str, whole: str, cents: str, post: str) -> None:
    text = f"{pre} {whole}.{cents} {post}"
    assert redact(text) == text


@given(_WORDS, _routing, _WORDS)
def test_routing_keeps_last_four_only(pre: str, number: str, post: str) -> None:
    out = redact(f"{pre} {number} {post}")
    assert number not in out
    assert f"****{number[-4:]}" in out


@given(_WORDS, st.lists(_digits(4), min_size=4, max_size=4), st.sampled_from([" ", "-"]), _WORDS)
def test_split_card_number_is_masked(pre: str, groups: list[str], sep: str, post: str) -> None:
    card = sep.join(groups)
    out = redact(f"{pre} {card} {post}")
    assert card not in out
    assert f"****{groups[-1]}" in out
    assert "".join(groups[:3]) not in out.replace(sep, "")


@given(_WORDS, _email, _WORDS)
def test_email_never_survives(pre: str, email: str, post: str) -> None:
    out = redact(f"{pre} {email} {post}")
    assert email not in out
    assert "@" not in out
    assert "[EMAIL]" in out


@given(_WORDS, _phone, _WORDS)
def test_phone_never_survives(pre: str, phone: str, post: str) -> None:
    out = redact(f"{pre} {phone} {post}")
    assert phone not in out
    assert "[PHONE]" in out


@settings(max_examples=300)
@given(st.text(max_size=200))
def test_idempotent(text: str) -> None:
    once = redact(text)
    assert redact(once) == once


@given(_WORDS, _ssn, _account, _email, _phone)
def test_idempotent_on_sensitive_text(
    pre: str, ssn: str, acct: str, email: str, phone: str
) -> None:
    once = redact(f"{pre} {ssn} {acct} {email} {phone}")
    assert redact(once) == once


def test_benign_text_unchanged() -> None:
    for text in [
        "Paid $1,234.56 on 2026-11-28",
        "Balance 1,234,567.89 and 12.50",
        "card x1234 or ****1234 or ...1234",
        "Statement for 2026, fiscal 2025",
        "Plain words only.",
        "",
    ]:
        assert redact(text) == text


def test_known_forms() -> None:
    assert redact("ssn 123-45-6789 / 123 45 6789") == "ssn [SSN] / [SSN]"
    assert redact("card 4111 1111 1111 1111") == "card ****1111"
    assert redact("routing 021000021") == "routing ****0021"
    assert redact("SSN: 123456789") == "SSN: [SSN]"
    assert redact("acct 1234.5678.9012") == "acct ****9012"
    assert redact("paid 1234.56 and 1,234.56") == "paid 1234.56 and 1,234.56"
    assert redact("mail a.b@example.com") == "mail [EMAIL]"


def test_payload_nested_and_keys() -> None:
    payload = {
        "123-45-6789": ["acct 12345678", ("a@b.com", 7, None, 1.5, True)],
        "n": {"phone": "555-123-4567", "ok": "2026-11-28"},
    }
    out = redact_payload(payload)
    assert out == {
        "[SSN]": ["acct ****5678", ("[EMAIL]", 7, None, 1.5, True)],
        "n": {"phone": "[PHONE]", "ok": "2026-11-28"},
    }
    assert isinstance(out, dict)
    assert isinstance(out["[SSN]"], list)
    assert isinstance(out["[SSN]"][1], tuple)


def test_payload_key_collision_keeps_entries() -> None:
    out = redact_payload({"a@b.com": 1, "c@d.com": 2})
    assert isinstance(out, dict)
    assert sorted(out.values()) == [1, 2]


def test_corpus_of_1000_has_zero_leaks() -> None:
    rng = random.Random(20261128)  # noqa: S311

    def d(n: int) -> str:
        return "".join(rng.choice("0123456789") for _ in range(n))

    fillers = ["paid rent", "note:", "see", "for", "ref", "thanks,", "call"]
    secrets: list[tuple[str, str, str]] = []  # (text, needle, kind)
    for i in range(1000):
        kind = i % 5
        if kind == 0:
            s = f"{d(3)}-{d(2)}-{d(4)}"
            needle = s.replace("-", "")
        elif kind == 1:
            s = d(rng.randint(8, 19))
            needle = s[:-4]
        elif kind == 2:
            s = d(9)
            needle = s[:-4]
        elif kind == 3:
            s = f"u{d(4)}.x@mail{d(1)}.example.com"
            needle = s
        else:
            s = f"({d(3)}) {d(3)}-{d(4)}"
            needle = s
        text = f"{rng.choice(fillers)} {s} {rng.choice(fillers)}"
        secrets.append((text, needle, str(kind)))
    leaks = [
        text
        for text, needle, _ in secrets
        if needle in redact(text).replace("-", "").replace(" ", "") or needle in redact(text)
    ]
    assert leaks == []
