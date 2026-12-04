"""Tests for the listing source registry."""

from __future__ import annotations

import httpx
import pytest

from immo_buzz.config import Settings
from immo_buzz.scraper.areas import SearchArea
from immo_buzz.scraper.base import ListingSource, RawListing, SourceBlockedError
from immo_buzz.scraper.geocoding import GeoPoint
from immo_buzz.scraper.registry import SOURCES, build_sources, validate_source_names

AREA = SearchArea(center=GeoPoint(50.6310, 3.0468), radius_km=5.0, label="Lille")


class DummySource:
    def __init__(self, name: str) -> None:
        self.name = name

    def close(self) -> None:
        return None

    def fetch(self, *, page: int, page_size: int) -> list[RawListing]:
        del page, page_size
        return []

    def iter_listings(self, *, max_pages: int, page_size: int) -> list[RawListing]:
        del max_pages, page_size
        return []


def test_bienici_is_registered() -> None:
    assert "bienici" in SOURCES


def test_validate_source_names_deduplicates() -> None:
    assert validate_source_names(["bienici", "bienici"]) == ["bienici"]


@pytest.mark.parametrize("names", [[], ["bienici", "nope"]])
def test_validate_source_names_rejects_unknown_or_empty(names: list[str]) -> None:
    with pytest.raises(ValueError):
        validate_source_names(names)


def test_build_sources_skips_the_sources_failing_at_setup() -> None:
    def ok(settings: Settings, area: SearchArea) -> ListingSource:
        del settings, area
        return DummySource("ok")

    def blocked(settings: Settings, area: SearchArea) -> ListingSource:
        del settings, area
        raise SourceBlockedError("captcha")

    def offline(settings: Settings, area: SearchArea) -> ListingSource:
        del settings, area
        raise httpx.ConnectError("unreachable")

    sources, failures = build_sources(
        ["blocked", "ok", "offline"],
        Settings(),
        AREA,
        registry={"ok": ok, "blocked": blocked, "offline": offline},
    )

    assert [source.name for source in sources] == ["ok"]
    assert set(failures) == {"blocked", "offline"}
