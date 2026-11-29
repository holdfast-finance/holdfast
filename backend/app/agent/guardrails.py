"""Pure redaction of advisor text and outbound payloads."""

import re

_SHORT_MASK = r"(?:\*{4}|[xX]|\.\.\.)\d{4}(?!\d)"
_CONTACT = re.compile(
    r"(?P<EMAIL>(?<![\w.!#$%&'*+/=?^`{|}~@-])"
    r"[\w.!#$%&'*+/=?^`{|}~-]{1,64}+@"
    r"(?:[^\W_](?:[^\W_]|-){0,62}\.){1,127}"
    r"[^\W\d_]{2,63}(?![\w-]))"
    rf"|(?:{_SHORT_MASK})"
    r"|(?P<SSN>(?<!\d)\d{3}[- \t]++\d{2}[- \t]++\d{4}(?!\d))"
    r"|(?P<PHONE>(?<!\d)(?:"
    r"(?:\+?1[ .-]?)?(?:\(\d{3}\)[ \t]*+|\d{3}[ .-])\d{3}[ .-]\d{4}"
    r"|\+\d{8,15}|\+(?=(?:[ -]?\d){8})\d{1,3}(?:[ -]\d{2,4}){2,4}"
    r")(?!\d))"
)

# A bare 9-digit run right after an SSN word is an SSN, so it keeps no digits.
_SSN_WORD = re.compile(
    r"(?<![^\W\d_])(?P<word>ssn|social security(?: number)?|tax id|taxpayer id|tin|itin)"
    r"(?![^\W\d_])(?P<gap>\D{0,20}?)(?<!\d)\d{9}(?!\d)",
    re.IGNORECASE,
)

_DATE_OR_AMOUNT = (
    r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?!\d)"
    r"|\d{1,3}(?:,\d{3}(?!\d))++(?:\.\d{2}(?!\d))?"
    r"|\d++\.\d{2}(?!\d)"
)
# Each iteration consumes a whole digit group. A date or amount also ends a preceding run.
_NUMERIC = re.compile(
    rf"{_SHORT_MASK}|(?<!\d)(?:{_DATE_OR_AMOUNT}"
    rf"|(?P<run>\d++(?:[- \t]++(?!{_DATE_OR_AMOUNT})\d++|\.(?=\d{{3}})\d++)*+))"
)
_NON_DIGIT = re.compile(r"\D")


def _mask_number(match: re.Match[str]) -> str:
    run = match["run"]
    if run is not None:
        digits = _NON_DIGIT.sub("", run)
        if len(digits) >= 8:
            return f"****{digits[-4:]}"
    return match[0]


def redact(text: str) -> str:
    """Remove contact details and SSNs, then keep only the last four of long numbers.

    Conventional phone formatting takes precedence over account masking. Bare digit runs
    use the account mask because they carry no phone formatting.
    """
    text = _SSN_WORD.sub(lambda match: f"{match['word']}{match['gap']}[SSN]", text)
    text = _CONTACT.sub(lambda match: f"[{match.lastgroup}]" if match.lastgroup else match[0], text)
    return _NUMERIC.sub(_mask_number, text)


def _suffix_key(key: object, number: int) -> object:
    if isinstance(key, str):
        return f"{key} [{number}]"
    if isinstance(key, tuple):
        for index, item in enumerate(key):
            suffixed = _suffix_key(item, number)
            if suffixed is not item:
                return (*key[:index], suffixed, *key[index + 1 :])
    return key


def redact_payload(obj: object) -> object:
    """Redact string values and keys, preserving container types and entries."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [redact_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_payload(item) for item in obj)
    if isinstance(obj, dict):
        items = [(redact_payload(key), value) for key, value in obj.items()]
        # Reserve existing keys before numbering collisions so no entry gets overwritten.
        reserved = {key for key, _ in items}
        result: dict[object, object] = {}
        counts: dict[object, int] = {}
        for key, value in items:
            distinct = key
            if key in result:
                number = counts.get(key, 1) + 1
                distinct = _suffix_key(key, number)
                while distinct in reserved or distinct in result:
                    number += 1
                    distinct = _suffix_key(key, number)
                counts[key] = number
            result[distinct] = redact_payload(value)
        return result
    return obj
