"""Tests for the city + radius search area resolution."""

from __future__ import annotations

import pytest

from immo_buzz.db.models import PropertyType
from immo_buzz.scraper.areas import MAX_COMMUNES, SearchArea, resolve_search_area
from immo_buzz.scraper.base import RawListing
from immo_buzz.scraper.geocoding import Commune, GeoPoint

LILLE = GeoPoint(latitude=50.6310, longitude=3.0468)
PARIS = GeoPoint(latitude=48.8566, longitude=2.3522)


class StubResolver:
    """Resolver returning a canned center and canned communes."""

    def __init__(self, communes: list[Commune]) -> None:
        self._communes = communes
        self.cities: list[str] = []

    def resolve_city(self, name: str) -> GeoPoint:
        self.cities.append(name)
        return LILLE

    def communes_in_radius(self, center: GeoPoint, radius_km: float) -> list[Commune]:
        del center, radius_km
        return list(self._communes)


def _commune(name: str, insee: str) -> Commune:
    return Commune(name=name, insee_code=insee, center=LILLE, postal_codes=("59000",))


def _listing(latitude: float | None, longitude: float | None) -> RawListing:
    return RawListing(
        source="stub",
        source_id="1",
        title="Appartement",
        property_type=PropertyType.FLAT,
        price=100_000.0,
        city="Lille",
        url="https://example.test/1",
        latitude=latitude,
        longitude=longitude,
    )


def test_search_area_contains_uses_the_radius() -> None:
    area = SearchArea(center=LILLE, radius_km=5.0)
    near = GeoPoint(latitude=50.6400, longitude=3.0500)
    far = GeoPoint(latitude=50.8600, longitude=3.0500)

    assert area.contains(LILLE) is True
    assert area.contains(near) is True
    assert area.contains(far) is False


def test_search_area_rejects_non_positive_radius() -> None:
    with pytest.raises(ValueError):
        SearchArea(center=LILLE, radius_km=0)


def test_contains_listing_checks_the_listing_coordinates() -> None:
    near_area = SearchArea(center=GeoPoint(50.6330, 3.0580), radius_km=1.0)
    far_area = SearchArea(center=PARIS, radius_km=1.0)
    listing = _listing(50.632, 3.06)

    assert near_area.contains_listing(listing) is True
    assert far_area.contains_listing(listing) is False


def test_contains_listing_keeps_listings_without_coordinates() -> None:
    area = SearchArea(center=PARIS, radius_km=1.0)

    assert area.contains_listing(_listing(None, None)) is True


def test_resolve_search_area_lists_the_communes() -> None:
    resolver = StubResolver([_commune("Lille", "59350"), _commune("Roubaix", "59512")])

    area = resolve_search_area("Lille", 10.0, resolver)  # type: ignore[arg-type]

    assert area.center == LILLE
    assert area.radius_km == 10.0
    assert area.label == "Lille"
    assert [commune.insee_code for commune in area.communes] == ["59350", "59512"]
    assert resolver.cities == ["Lille"]


def test_resolve_search_area_caps_the_number_of_communes() -> None:
    communes = [_commune(f"C{i}", str(i)) for i in range(MAX_COMMUNES + 5)]

    area = resolve_search_area("Lille", 50.0, StubResolver(communes))  # type: ignore[arg-type]

    assert len(area.communes) == MAX_COMMUNES


def test_resolve_search_area_raises_without_communes() -> None:
    with pytest.raises(ValueError):
        resolve_search_area("Lille", 10.0, StubResolver([]))  # type: ignore[arg-type]
