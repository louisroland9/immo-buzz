"""Tests for the geocoding helpers (city resolution and radius search)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from immo_buzz.scraper.geocoding import (
    COMMUNES_URL,
    GeoPoint,
    GeoResolver,
    haversine_km,
)

LILLE = GeoPoint(latitude=50.6310, longitude=3.0468)
PARIS = GeoPoint(latitude=48.8566, longitude=2.3522)


class StubResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        return None

    def json(self) -> list[dict[str, Any]]:
        return self._payload


class RouteClient:
    """Client returning canned communes for the ``geo.api.gouv.fr`` endpoint."""

    def __init__(self, *, communes: list[dict[str, Any]] | None = None) -> None:
        self._communes = communes or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> StubResponse:
        self.calls.append((url, params or {}))
        if url == COMMUNES_URL:
            return StubResponse(self._communes)
        raise AssertionError(f"unexpected url {url}")

    def close(self) -> None:
        return None


def make_resolver(client: RouteClient) -> GeoResolver:
    return GeoResolver(client=client, request_delay_s=0.0)  # type: ignore[arg-type]


def test_haversine_km_matches_a_known_distance() -> None:
    # Paris - Lille is about 205 km as the crow flies.
    distance = haversine_km(LILLE, PARIS)
    assert distance == pytest.approx(205.0, abs=3.0)
    assert haversine_km(LILLE, LILLE) == pytest.approx(0.0)


def _record(name: str, insee: str, lon: float, lat: float) -> dict[str, Any]:
    return {
        "nom": name,
        "code": insee,
        "centre": {"type": "Point", "coordinates": [lon, lat]},
        "codesPostaux": ["59000"],
    }


def test_resolve_city_queries_geo_api_by_name() -> None:
    client = RouteClient(
        communes=[
            _record("Lille", "59350", 3.0468, 50.6311),
            _record("Lillers", "62516", 2.4824, 50.5622),
        ]
    )

    center = make_resolver(client).resolve_city("Lille")

    assert center.latitude == pytest.approx(50.6311)
    assert center.longitude == pytest.approx(3.0468)
    url, params = client.calls[0]
    assert url == COMMUNES_URL
    assert params["nom"] == "Lille"
    assert params["boost"] == "population"


def test_resolve_city_prefers_the_exact_name_over_population_order() -> None:
    client = RouteClient(
        communes=[
            _record("Villeneuve-d'Ascq", "59009", 3.14, 50.62),
            _record("Villeneuve", "04242", 5.86, 43.89),
        ]
    )

    center = make_resolver(client).resolve_city("villeneuve")

    assert center.longitude == pytest.approx(5.86)


def test_resolve_city_matches_ignoring_accents_and_hyphens() -> None:
    client = RouteClient(
        communes=[
            _record("Marcq-en-Barœul", "59378", 3.09, 50.67),
            _record("Saint-André-lez-Lille", "59527", 3.04, 50.66),
        ]
    )

    center = make_resolver(client).resolve_city("saint andre lez lille")

    assert center.longitude == pytest.approx(3.04)


def test_resolve_city_falls_back_to_the_first_candidate() -> None:
    client = RouteClient(communes=[_record("Lille", "59350", 3.0468, 50.6311)])

    center = make_resolver(client).resolve_city("Lil")

    assert center.longitude == pytest.approx(3.0468)


def test_resolve_city_raises_when_not_found() -> None:
    client = RouteClient(communes=[{"nom": "SansCentre", "code": "00000"}])

    with pytest.raises(ValueError):
        make_resolver(client).resolve_city("inconnue")


def test_resolve_city_raises_on_empty_name() -> None:
    client = RouteClient(communes=[])

    with pytest.raises(ValueError):
        make_resolver(client).resolve_city("   ")
    assert client.calls == []


def test_communes_in_radius_maps_the_center_point() -> None:
    client = RouteClient(
        communes=[
            {
                "nom": "Lille",
                "code": "59350",
                "centre": {"type": "Point", "coordinates": [3.0468, 50.6310]},
                "codesPostaux": ["59000", "59160"],
            },
            {"nom": "SansCentre", "code": "00000"},
        ]
    )

    communes = make_resolver(client).communes_in_radius(LILLE, 5.0)

    assert [commune.name for commune in communes] == ["Lille"]
    assert communes[0].insee_code == "59350"
    assert communes[0].postal_codes == ("59000", "59160")
    assert communes[0].center.latitude == pytest.approx(50.6310)
    assert communes[0].center.longitude == pytest.approx(3.0468)
    url, params = client.calls[0]
    assert url == COMMUNES_URL
    assert params["radius"] == 5000
    assert params["lat"] == pytest.approx(50.6310)
    assert params["lon"] == pytest.approx(3.0468)


def test_communes_in_radius_rejects_non_positive_radius() -> None:
    client = RouteClient(communes=[])

    with pytest.raises(ValueError):
        make_resolver(client).communes_in_radius(LILLE, 0)


def test_network_error_is_propagated() -> None:
    class FailingClient(RouteClient):
        def get(self, url: str, params: dict[str, Any] | None = None) -> StubResponse:
            del url, params
            raise httpx.ConnectError("network unavailable")

    with pytest.raises(httpx.ConnectError):
        make_resolver(FailingClient()).resolve_city("Lille")
