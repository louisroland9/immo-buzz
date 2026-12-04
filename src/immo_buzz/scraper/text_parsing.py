"""Source-agnostic helpers that read French listing payloads and free text.

Listing platforms rarely expose the property tax or the current rent as
structured fields: they are written in the description. These helpers are
shared by every source so the extraction rules stay consistent.
"""

from __future__ import annotations

import html
import re
from typing import Any

# The property tax is rarely a structured field: it is usually mentioned
# in the free text description ("Taxe fonciere : 436 EUR"). The pattern accepts
# an optional colon, thousands separators (space, narrow no-break space, dot)
# and a currency suffix.
_SPACES = "\u00a0\u202f"
_PROPERTY_TAX_PATTERN = re.compile(
    rf"taxe[\s{_SPACES}]+fonci[eè]re\b[^\d]{{0,12}}?([0-9][0-9\s{_SPACES}.,]*)",
    re.IGNORECASE,
)
# The current rent is likewise only written in the free text ("Loyer : 712 EUR",
# "loyers actuels : 900 EUR"). The optional words cover the usual phrasings.
_RENT_PATTERN = re.compile(
    rf"loyers?[\s{_SPACES}]+(?:actuel[s]?|mensuel[s]?|net[s]?|hc|cc|hors[\s{_SPACES}]+charges|"
    rf"charges[\s{_SPACES}]+comprises|trimestriel(?:le)?s?|semestriel(?:le)?s?|"
    rf"annuel(?:le)?s?|hebdomadaire)?[\s{_SPACES}]*:?[\s{_SPACES}]*"
    rf"([0-9][0-9\s{_SPACES}.,]*)",
    re.IGNORECASE,
)
# The declared rent is sometimes expressed per quarter, semester or year
# ("Loyer 900 EUR par trimestre", "Loyer 300 EUR par semaine"). The period
# follows the amount, so it has to be read from the trailing text and used to
# bring the value back to a month. Partial months (weeks) are kept as floats.
_RENT_PERIOD_PATTERN = re.compile(
    rf"(?:par[\s{_SPACES}]+|/[\s{_SPACES}]*)(trimestre|semestre|an|ann[ée]e|mois|semaine)"
    rf"\b|trimestriel(?:le)?s?\b|semestriel(?:le)?s?\b|annuel(?:le)?s?\b|"
    rf"mensuel(?:le)?s?\b|hebdomadaire\b",
    re.IGNORECASE,
)
# Average number of months covered by each declared period. A month is not a
# whole number of weeks, hence the fractional value for the weekly case.
_RENT_PERIOD_MONTHS: dict[str, float] = {
    "trimestre": 3.0,
    "trimestriel": 3.0,
    "trimestrielle": 3.0,
    "semestre": 6.0,
    "semestriel": 6.0,
    "semestrielle": 6.0,
    "an": 12.0,
    "annee": 12.0,
    "annuel": 12.0,
    "annuelle": 12.0,
    "mois": 1.0,
    "mensuel": 1.0,
    "mensuelle": 1.0,
    "semaine": 12 / 52,
    "hebdomadaire": 12 / 52,
}
_HTML_TAG = re.compile(r"<[^>]+>")

# Below/above these bounds the parsed value is considered a parsing artefact.
MIN_PLAUSIBLE_PROPERTY_TAX = 10.0
MAX_PLAUSIBLE_PROPERTY_TAX = 100_000.0
MIN_PLAUSIBLE_MONTHLY_RENT = 50.0
MAX_PLAUSIBLE_MONTHLY_RENT = 10_000.0


def as_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def as_int(value: Any) -> int | None:
    number = as_float(value)
    return int(number) if number is not None else None


def as_energy_class(value: Any) -> str | None:
    if not value:
        return None
    return str(value).strip().upper()


def as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def parse_property_tax(description: Any) -> float | None:
    """Extract the declared property tax from a listing description.

    Sources rarely expose a dedicated field: the amount is only written in the free
    text (``Taxe fonciere : 436 EUR``). Returns ``None`` when the tax is not
    mentioned, or when the parsed amount is implausible.
    """
    if not isinstance(description, str) or not description:
        return None

    text = _HTML_TAG.sub(" ", html.unescape(description))
    match = _PROPERTY_TAX_PATTERN.search(text)
    if match is None:
        return None

    value = parse_amount(match.group(1))
    if value is None:
        return None
    if not MIN_PLAUSIBLE_PROPERTY_TAX <= value <= MAX_PLAUSIBLE_PROPERTY_TAX:
        return None
    return round(value, 2)


def parse_monthly_rent(description: Any) -> float | None:
    """Extract the declared current monthly rent from a listing description.

    Sources rarely expose a dedicated field: the rent is only written in the free
    text (``Loyer : 712 EUR``). The value can be declared per quarter, semester
    or year (``Loyer 900 EUR par trimestre``): it is normalized to a monthly
    amount. Returns ``None`` when it is not mentioned, or when the parsed
    amount is implausible.
    """
    if not isinstance(description, str) or not description:
        return None

    text = _HTML_TAG.sub(" ", html.unescape(description))
    match = _RENT_PATTERN.search(text)
    if match is None:
        return None

    value = parse_amount(match.group(1))
    if value is None:
        return None

    months = detect_rent_period_months(text, match.start(), match.end())
    monthly = value / months
    if not MIN_PLAUSIBLE_MONTHLY_RENT <= monthly <= MAX_PLAUSIBLE_MONTHLY_RENT:
        return None
    return round(monthly, 2)


def detect_rent_period_months(text: str, start: int, end: int) -> float:
    """Return the number of months covered by the rent period around ``end``.

    The period can follow the amount ("900 EUR par trimestre") or qualify it
    from the front ("Loyer trimestriel : 900 EUR"). Only the few characters
    surrounding the match are inspected so a period belonging to another
    sentence is not captured. A weekly period yields a fractional amount of
    months. When no period is mentioned the rent is assumed to be monthly,
    which is the usual phrasing.
    """
    window = text[max(start - 20, 0) : end + 40]
    period = _RENT_PERIOD_PATTERN.search(window)
    if period is None:
        return 1.0
    label = (period.group(1) or period.group(0)).lower()
    label = label.removeprefix("par ").strip()
    return _RENT_PERIOD_MONTHS.get(label, 1.0)


def parse_amount(raw: str) -> float | None:
    """Turn a human formatted amount (``1 200,50``) into a float.

    Both ``1 200,50`` and ``1.200,50``/``1,200.50`` are supported: a separator
    followed by exactly three digits is a thousands separator, otherwise it is
    a decimal mark.
    """
    cleaned = raw.replace("\u00a0", "").replace("\u202f", "").replace(" ", "").strip()
    # A trailing separator followed by one or two digits is a decimal mark.
    decimal_separator: str | None = None
    for separator in (",", "."):
        if re.search(rf"\{separator}\d{{1,2}}$", cleaned):
            decimal_separator = separator
            break

    if decimal_separator is not None:
        integer_part = cleaned[: cleaned.rfind(decimal_separator)].replace(",", "")
        integer_part = integer_part.replace(".", "")
        fraction = cleaned[cleaned.rfind(decimal_separator) + 1 :]
        cleaned = f"{integer_part}.{fraction}"
    else:
        cleaned = cleaned.replace(",", "").replace(".", "")

    try:
        return float(cleaned)
    except ValueError:
        return None
