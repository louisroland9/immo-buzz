"""Search areas: a city center plus a radius, expanded to its communes.

The area is resolved once, independently from any listing platform. Each
source then translates the communes (INSEE and postal codes) into its own
location filters.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from immo_buzz.scraper.base import RawListing
from immo_buzz.scraper.geocoding import (
    Commune,
    GeoPoint,
    GeoResolver,
    haversine_km,
)

logger = logging.getLogger(__name__)

# Guard rail: a very large radius would resolve hundreds of communes and
# trigger one paginated walk per commune, which is abusive.
MAX_COMMUNES = 200


@dataclass(frozen=True)
class SearchArea:
    """A geographic search: a center point, a radius and its communes."""

    center: GeoPoint
    radius_km: float
    label: str = ""
    communes: tuple[Commune, ...] = ()

    def __post_init__(self) -> None:
        if self.radius_km <= 0:
            raise ValueError("radius must be positive")

    def contains(self, point: GeoPoint) -> bool:
        """Return ``True`` when ``point`` lies within the radius."""
        return haversine_km(self.center, point) <= self.radius_km

    def contains_listing(self, listing: RawListing) -> bool:
        """Keep a listing only when it falls inside the search radius.

        A commune covers an area wider than the radius, so the distance is
        checked on the listing coordinates when the source exposes them.
        Listings without coordinates are kept, as their location is unknown.
        """
        if listing.latitude is None or listing.longitude is None:
            return True
        return self.contains(
            GeoPoint(latitude=listing.latitude, longitude=listing.longitude)
        )


def resolve_search_area(
    city: str, radius_km: float, resolver: GeoResolver
) -> SearchArea:
    """Geocode ``city`` and list the communes within ``radius_km`` of it.

    Raises :class:`ValueError` when the city is unknown or no commune falls
    inside the radius.
    """
    center = resolver.resolve_city(city)
    communes = resolver.communes_in_radius(center, radius_km)
    if len(communes) > MAX_COMMUNES:
        logger.warning(
            "area %s covers %s communes, capped at %s",
            city,
            len(communes),
            MAX_COMMUNES,
        )
        communes = communes[:MAX_COMMUNES]
    if not communes:
        raise ValueError("no commune found in the search radius")
    return SearchArea(
        center=center, radius_km=radius_km, label=city, communes=tuple(communes)
    )
