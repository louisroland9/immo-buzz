"""Geographic helpers used to resolve a city and a search radius.

Everything goes through ``geo.api.gouv.fr`` (Etalab), a public and keyless
service that resolves a city name and lists the French communes whose center
falls inside a radius. It is independent from any listing platform, so every
source shares the same search area.
"""

from __future__ import annotations

import logging
import math
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx

from immo_buzz.config import DEFAULT_REQUEST_DELAY_S
from immo_buzz.scraper.text_parsing import as_float

logger = logging.getLogger(__name__)

COMMUNES_URL = "https://geo.api.gouv.fr/communes"
COMMUNE_FIELDS = "nom,code,centre,codesPostaux"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Mean Earth radius, used by the haversine formula.
EARTH_RADIUS_KM = 6371.0088


@dataclass(frozen=True)
class GeoPoint:
    """A WGS84 coordinate."""

    latitude: float
    longitude: float


@dataclass(frozen=True)
class Commune:
    """A French commune with its center point."""

    name: str
    insee_code: str
    center: GeoPoint
    postal_codes: tuple[str, ...] = ()


def haversine_km(a: GeoPoint, b: GeoPoint) -> float:
    """Return the great-circle distance between two points, in kilometers."""
    lat1, lon1 = math.radians(a.latitude), math.radians(a.longitude)
    lat2, lon2 = math.radians(b.latitude), math.radians(b.longitude)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def _build_client() -> httpx.Client:
    transport = httpx.HTTPTransport(retries=3)
    return httpx.Client(
        timeout=30.0,
        transport=transport,
        headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
        follow_redirects=True,
    )


class GeoResolver:
    """Resolve a city name and the communes around a point."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
    ) -> None:
        self._delay = request_delay_s
        self._client = client or _build_client()

    def close(self) -> None:
        self._client.close()

    def _sleep(self) -> None:
        if self._delay > 0:
            import time

            time.sleep(self._delay)

    def resolve_city(self, name: str) -> GeoPoint:
        """Resolve a city name to its center point through ``geo.api.gouv.fr``.

        The name search returns homonyms and partial matches ranked by
        population. An exact (accent and case insensitive) name match wins,
        otherwise the most populated candidate is kept.
        Raises :class:`ValueError` when the city cannot be resolved.
        """
        query = name.strip()
        if not query:
            raise ValueError("a city name is required")

        response = self._client.get(
            COMMUNES_URL,
            params={
                "nom": query,
                "fields": COMMUNE_FIELDS,
                "boost": "population",
                "limit": 10,
            },
        )
        response.raise_for_status()
        self._sleep()
        candidates = [
            commune
            for item in response.json()
            if (commune := _parse_commune(item)) is not None
        ]
        if not candidates:
            raise ValueError(f"city not found: {name!r}")

        wanted = _normalize_name(query)
        for commune in candidates:
            if _normalize_name(commune.name) == wanted:
                return commune.center
        return candidates[0].center

    def communes_in_radius(self, center: GeoPoint, radius_km: float) -> list[Commune]:
        """Return the communes whose center falls within ``radius_km``."""
        if radius_km <= 0:
            raise ValueError("radius must be positive")

        response = self._client.get(
            COMMUNES_URL,
            params={
                "lat": center.latitude,
                "lon": center.longitude,
                "radius": int(radius_km * 1000),
                "fields": COMMUNE_FIELDS,
                "limit": 1000,
            },
        )
        response.raise_for_status()
        self._sleep()
        payload: list[dict[str, Any]] = response.json()

        return [
            commune for item in payload if (commune := _parse_commune(item)) is not None
        ]


def _parse_commune(item: Any) -> Commune | None:
    """Map a ``geo.api.gouv.fr`` commune record, or ``None`` when incomplete."""
    if not isinstance(item, dict):
        return None
    point = _center_from_commune(item.get("centre"))
    insee_code = item.get("code")
    if point is None or not insee_code:
        return None
    postal_codes = item.get("codesPostaux") or []
    return Commune(
        name=str(item.get("nom") or "").strip(),
        insee_code=str(insee_code),
        center=point,
        postal_codes=tuple(str(code) for code in postal_codes),
    )


def _normalize_name(name: str) -> str:
    """Fold case, accents and separators so "Saint-Andre" matches "saint andré"."""
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_name = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(ascii_name.casefold().replace("-", " ").replace("'", " ").split())


def _center_from_commune(center: Any) -> GeoPoint | None:
    if not isinstance(center, dict):
        return None
    coordinates = center.get("coordinates")
    if not isinstance(coordinates, (list, tuple)) or len(coordinates) != 2:
        return None
    longitude = as_float(coordinates[0])
    latitude = as_float(coordinates[1])
    if longitude is None or latitude is None:
        return None
    return GeoPoint(latitude=latitude, longitude=longitude)
