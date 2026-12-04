"""Bien'ici listing source.

Bien'ici exposes the JSON endpoint ``/realEstateAds.json`` without any
authentication. Returned fields are mapped to the internal ``RawListing``
contract so the financial engine stays source agnostic.

The endpoint is undocumented and may change without notice: keep the mapping
isolated in this module.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import httpx

from immo_buzz.config import DEFAULT_PAGE_SIZE, DEFAULT_REQUEST_DELAY_S
from immo_buzz.db.models import PropertyType
from immo_buzz.scraper.areas import SearchArea
from immo_buzz.scraper.base import RawListing
from immo_buzz.scraper.geocoding import Commune
from immo_buzz.scraper.text_parsing import (
    as_bool,
    as_energy_class,
    as_float,
    as_int,
    as_text,
    parse_monthly_rent,
    parse_property_tax,
)

logger = logging.getLogger(__name__)

API_URL = "https://www.bienici.com/realEstateAds.json"
AD_API_URL = "https://www.bienici.com/realEstateAd.json"
AD_BASE_URL = "https://www.bienici.com/annonce"
SUGGEST_URL = "https://res.bienici.com/suggest.json"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Bien'ici typology mapped to the internal typology.
PROPERTY_TYPE_MAPPING: dict[str, PropertyType] = {
    "flat": PropertyType.FLAT,
    "apartment": PropertyType.FLAT,
    "house": PropertyType.HOUSE,
    "building": PropertyType.BUILDING,
    "parking": PropertyType.PARKING,
    "garage": PropertyType.PARKING,
    "box": PropertyType.PARKING,
}

# Labels used when the source leaves the title empty.
PROPERTY_TYPE_LABELS: dict[PropertyType, str] = {
    PropertyType.FLAT: "Appartement",
    PropertyType.HOUSE: "Maison",
    PropertyType.BUILDING: "Immeuble",
    PropertyType.PARKING: "Parking",
}

# Guard rail: the API refuses requests beyond this offset.
MAX_OFFSET = 2400


class BieniciSource:
    """Fetch raw listings for a set of Bien'ici zones."""

    name = "bienici"

    def __init__(
        self,
        zone_ids: list[str],
        *,
        property_types: tuple[PropertyType, ...] = tuple(PropertyType),
        client: httpx.Client | None = None,
        request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
    ) -> None:
        if not zone_ids:
            raise ValueError("at least one zone id is required")
        self._zone_ids = zone_ids
        self._property_types = property_types
        self._delay = request_delay_s
        self._client = client or build_client()

    @classmethod
    def from_area(
        cls,
        area: SearchArea,
        *,
        client: httpx.Client | None = None,
        request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
    ) -> BieniciSource:
        """Build a source covering ``area`` by resolving its Bien'ici zones."""
        http = client or build_client()
        try:
            zone_ids = resolve_zone_ids(
                area.communes,
                lambda query: suggest(http, query, request_delay_s=request_delay_s),
            )
        except Exception:
            if client is None:
                http.close()
            raise
        logger.info(
            "resolved %s (%s km) to %s Bien'ici zones",
            area.label or "area",
            area.radius_km,
            len(zone_ids),
        )
        return cls(zone_ids, client=http, request_delay_s=request_delay_s)

    def close(self) -> None:
        self._client.close()

    def _build_filters(
        self, page: int, page_size: int, zone_ids: list[str] | None = None
    ) -> str:
        payload = {
            "size": min(page_size, DEFAULT_PAGE_SIZE),
            "from": max(page, 0) * page_size,
            "filterType": "buy",
            "propertyType": [pt.value for pt in self._property_types],
            "zoneIdsByTypes": {"zoneIds": list(zone_ids or self._zone_ids)},
            "sortBy": "publicationDate",
            "sortOrder": "desc",
            "onTheMarket": [True],
        }
        return json.dumps(payload, separators=(",", ":"))

    def _fetch_page(
        self, *, page: int, page_size: int, zone_ids: list[str]
    ) -> list[RawListing]:
        """Fetch a single page restricted to an explicit list of zones."""
        offset = max(page, 0) * page_size
        if offset > MAX_OFFSET:
            logger.info("bienici: offset %s beyond guard rail, stopping", offset)
            return []

        response = self._client.get(
            API_URL,
            params={"filters": self._build_filters(page, page_size, zone_ids)},
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        ads = payload.get("realEstateAds") or []

        if self._delay > 0:
            time.sleep(self._delay)

        return [listing for ad in ads if (listing := self._map_ad(ad)) is not None]

    def fetch(
        self, *, page: int = 0, page_size: int = DEFAULT_PAGE_SIZE
    ) -> list[RawListing]:
        """Return the raw listings of a single global page (all zones at once)."""
        return self._fetch_page(page=page, page_size=page_size, zone_ids=self._zone_ids)

    def iter_listings(self, *, max_pages: int, page_size: int) -> list[RawListing]:
        """Walk every zone independently and deduplicate the listings.

        The search endpoint paginates globally: querying all zones at once
        shares a single offset window across them, so recent ads from the
        busiest communes hide the rest. Querying one zone at a time gives each
        commune its own pagination window and greatly improves coverage.
        """
        seen: set[str] = set()
        collected: list[RawListing] = []
        for zone_id in self._zone_ids:
            for page in range(max_pages):
                batch = self._fetch_page(
                    page=page, page_size=page_size, zone_ids=[zone_id]
                )
                if not batch:
                    break
                for raw in batch:
                    if raw.source_id in seen:
                        continue
                    seen.add(raw.source_id)
                    collected.append(raw)
        return collected

    def is_available(self, source_id: str) -> bool | None:
        """Check whether an ad still exists on Bien'ici.

        The public listing page is a single-page application that always
        answers ``200``, even for unknown ids. Its detail API does return
        ``404`` for removed ads, so it is the reliable availability signal.
        """
        try:
            response = self._client.get(AD_API_URL, params={"id": source_id})
        except httpx.HTTPError as exc:
            logger.warning(
                "bienici: availability check failed for %s: %s", source_id, exc
            )
            return None

        if self._delay > 0:
            time.sleep(self._delay)

        if response.status_code in (404, 410):
            return False
        if 200 <= response.status_code < 300:
            return True

        logger.warning(
            "bienici: unexpected status %s while checking %s",
            response.status_code,
            source_id,
        )
        return None

    def _map_ad(self, ad: dict[str, Any]) -> RawListing | None:
        raw_type = str(ad.get("propertyType", "")).lower()
        property_type = PROPERTY_TYPE_MAPPING.get(raw_type)
        price = as_float(ad.get("price"))
        if property_type is None or price is None:
            return None

        surface = as_float(ad.get("surfaceArea"))
        district = ad.get("district") or {}
        postal_code = ad.get("postalCode") or district.get("postal_code")
        city = as_text(ad.get("city")) or as_text(district.get("libelle")) or ""
        district_name = as_text(ad.get("displayDistrictName")) or as_text(
            district.get("name")
        )

        if surface is not None:
            surface = round(surface, 2)

        latitude, longitude = _parse_position(ad.get("blurInfo"))

        return RawListing(
            source=self.name,
            source_id=str(ad.get("id")),
            title=_build_title(ad, property_type, city),
            property_type=property_type,
            price=price,
            surface=surface,
            city=city,
            postal_code=str(postal_code) if postal_code else None,
            district=district_name,
            url=f"{AD_BASE_URL}/{ad.get('id')}",
            latitude=latitude,
            longitude=longitude,
            description=ad.get("description") or None,
            rooms=as_int(ad.get("roomsQuantity")),
            energy_class=as_energy_class(ad.get("energyClassification")),
            works_signalled=as_bool(ad.get("workToDo")),
            property_tax=parse_property_tax(ad.get("description")),
            monthly_rent=parse_monthly_rent(ad.get("description")),
            published_at=_parse_datetime(ad.get("publicationDate")),
        )


def build_client() -> httpx.Client:
    """Return the HTTP client used for every Bien'ici endpoint."""
    transport = httpx.HTTPTransport(retries=3)
    return httpx.Client(
        timeout=30.0,
        transport=transport,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        },
        follow_redirects=True,
    )


def suggest(
    client: httpx.Client,
    query: str,
    *,
    request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
) -> list[dict[str, Any]]:
    """Return the raw Bien'ici suggest candidates for a free-text query."""
    text = query.strip()
    if not text:
        return []
    response = client.get(SUGGEST_URL, params={"q": text})
    response.raise_for_status()
    if request_delay_s > 0:
        time.sleep(request_delay_s)
    return response.json()


def resolve_zone_ids(
    communes: Sequence[Commune],
    suggest_fn: Callable[[str], list[dict[str, Any]]],
) -> list[str]:
    """Return the Bien'ici zone ids covering ``communes``.

    Each commune is mapped to its Bien'ici ``zoneId`` with the suggest
    endpoint. The result is deduplicated and raises :class:`ValueError` when
    nothing is found.
    """
    if not communes:
        raise ValueError("no commune found in the search radius")

    zone_ids: list[str] = []
    seen: set[str] = set()
    for commune in communes:
        zone_id = _resolve_zone_id(commune.name, commune.insee_code, suggest_fn)
        if zone_id and zone_id not in seen:
            seen.add(zone_id)
            zone_ids.append(zone_id)

    if not zone_ids:
        raise ValueError("no Bien'ici zone resolved for the search radius")
    return zone_ids


def _resolve_zone_id(
    name: str,
    insee_code: str,
    suggest_fn: Callable[[str], list[dict[str, Any]]],
) -> str | None:
    """Resolve a commune to a Bien'ici zone id, matched on the INSEE code.

    The suggest endpoint returns homonyms from other departments, so the INSEE
    code is the reliable discriminator. Falls back to the first ``city`` entry
    when no INSEE code matches (older delegated cities have no code).
    """
    fallback: str | None = None
    for suggestion in suggest_fn(name):
        if str(suggestion.get("type")) != "city":
            continue
        zone_ids = suggestion.get("zoneIds") or []
        if not zone_ids:
            continue
        if str(suggestion.get("insee_code")) == insee_code:
            return str(zone_ids[0])
        if fallback is None:
            fallback = str(zone_ids[0])

    if fallback is None:
        logger.info("no Bien'ici zone found for %s (%s)", name, insee_code)
    return fallback


def _build_title(ad: dict[str, Any], property_type: PropertyType, city: str) -> str:
    title = (ad.get("title") or "").strip()
    if title:
        return title
    label = PROPERTY_TYPE_LABELS[property_type]
    rooms = as_int(ad.get("roomsQuantity"))
    surface = as_float(ad.get("surfaceArea"))
    parts = [label]
    if rooms:
        parts.append(f"T{rooms}")
    if surface:
        parts.append(f"{surface:.0f} m2")
    if city:
        parts.append(city)
    return " ".join(parts)


def _parse_position(blur_info: Any) -> tuple[float | None, float | None]:
    """Extract ``(latitude, longitude)`` from the ``blurInfo`` block.

    Bien'ici hides the exact address behind a blurred position, exposed as
    ``blurInfo.position {lat, lng}``. Returns ``(None, None)`` when absent.
    """
    if not isinstance(blur_info, dict):
        return None, None
    position = blur_info.get("position")
    if not isinstance(position, dict):
        return None, None
    latitude = as_float(position.get("lat"))
    # The field is spelled ``lon`` in the live payload and ``lng`` in some
    # older recordings: both are accepted.
    longitude = as_float(position.get("lng", position.get("lon")))
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
