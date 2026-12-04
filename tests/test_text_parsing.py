"""Tests for the source-agnostic free-text parsing helpers."""

from __future__ import annotations

import pytest

from immo_buzz.scraper.text_parsing import (
    parse_amount,
    parse_monthly_rent,
    parse_property_tax,
)


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Taxe fonciere : 436 EUR.", 436.0),
        ("Taxe foncière: 1 200 €.", 1200.0),
        ("taxe fonciere de 1.200 €", 1200.0),
        ("Taxe fonciere 890,50 euros", 890.5),
        (
            "Taxe"
            + chr(0xA0)
            + "foncière"
            + chr(0xA0)
            + ":"
            + chr(0xA0)
            + "436"
            + chr(0xA0)
            + "€",
            436.0,
        ),
        ("DPE : C.<br>Taxe fonciere : 720 EUR.<br>Chauffage gaz.", 720.0),
    ],
)
def testparse_property_tax_reads_the_declared_amount(
    description: str, expected: float
) -> None:
    assert parse_property_tax(description) == expected


@pytest.mark.parametrize(
    "description",
    [
        None,
        "",
        "Bel appartement sans mention fiscale.",
        "Taxe fonciere : 5 EUR",  # implausible low
        "Taxe fonciere : 999 999 EUR",  # implausible high
    ],
)
def testparse_property_tax_returns_none_when_absent_or_implausible(
    description: str | None,
) -> None:
    assert parse_property_tax(description) is None


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Loyer : 712€.", 712.0),
        ("Loyer : 712 €.", 712.0),
        ("Loyer actuel : 1 200 €.", 1200.0),
        ("loyers mensuels : 890,50 euros", 890.5),
        ("SPECIAL INVESTISSEUR<br>Loyer : 712€ (date du bail 13/06/2013).", 712.0),
        ("Loyer hors charges : 950 €", 950.0),
        ("Loyer charges comprises : 1.050 €", 1050.0),
        # Periodic rents are normalized to a monthly amount.
        ("Loyer 900€ par trimestre", 300.0),
        ("Loyer : 900 € par trimestre", 300.0),
        ("Loyer trimestriel : 900 €", 300.0),
        ("Loyer 1 200 € par semestre", 200.0),
        ("Loyer 6 000 € par an", 500.0),
        ("Loyer 900 € par mois", 900.0),
        # A weekly rent covers 12/52 of a month, not a whole one.
        ("Loyer 300 € par semaine", 300 / (12 / 52)),
        ("Loyer 300 EUR/semaine", 300 / (12 / 52)),
        ("Loyer hebdomadaire : 300 €", 300 / (12 / 52)),
    ],
)
def testparse_monthly_rent_reads_the_declared_amount(
    description: str, expected: float
) -> None:
    assert parse_monthly_rent(description) == expected


@pytest.mark.parametrize(
    "description",
    [
        None,
        "",
        "Bel appartement sans mention de loyer.",
        "Loyer : 5 €",  # implausible low
        "Loyer : 50 000 €",  # implausible high
    ],
)
def testparse_monthly_rent_returns_none_when_absent_or_implausible(
    description: str | None,
) -> None:
    assert parse_monthly_rent(description) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("436", 436.0),
        ("1 200", 1200.0),
        ("1.200", 1200.0),
        ("1,200.50", 1200.5),
        ("1.200,50", 1200.5),
        ("890,5", 890.5),
        ("abc", None),
    ],
)
def test_parse_amount_handles_french_and_english_separators(
    raw: str, expected: float | None
) -> None:
    assert parse_amount(raw) == expected
