"""Contracts shared by every listing source."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from immo_buzz.db.models import PropertyType


class RawListing(BaseModel):
    """Normalized listing produced by a scraper before any computation."""

    model_config = ConfigDict(extra="ignore")

    source: str
    source_id: str
    title: str
    property_type: PropertyType

    price: float
    surface: float | None = None
    city: str
    postal_code: str | None = None
    district: str | None = None
    url: str

    # WGS84 coordinates of the listing, when exposed by the source.
    latitude: float | None = None
    longitude: float | None = None

    description: str | None = None
    rooms: int | None = None
    energy_class: str | None = None
    works_signalled: bool | None = None
    # Property tax declared in the listing text, when mentioned by the source.
    property_tax: float | None = None
    # Current monthly rent declared in the listing text, when mentioned.
    monthly_rent: float | None = None
    published_at: datetime | None = None


class SourceBlockedError(Exception):
    """Raised by a source when the platform refuses the scraper (anti-bot).

    The pipeline logs it and carries on with the other sources instead of
    aborting the whole run.
    """


@runtime_checkable
class ListingSource(Protocol):
    """Minimal interface a scraping backend must implement."""

    name: str

    def close(self) -> None:  # pragma: no cover - protocol definition
        """Release the network resources held by the source."""
        ...

    def fetch(
        self, *, page: int, page_size: int
    ) -> list[RawListing]:  # pragma: no cover - protocol definition
        """Return raw listings for the given page."""
        ...

    def iter_listings(
        self, *, max_pages: int, page_size: int
    ) -> list[RawListing]:  # pragma: no cover - protocol definition
        """Return the listings collected across the source search areas.

        Unlike :meth:`fetch`, which returns a single global page, this method
        walks every search area independently so the pagination window applies
        per area instead of being shared across all of them.
        """
        ...


@runtime_checkable
class ListingAvailabilityChecker(Protocol):
    """Optional capability used to detect listings removed from the source."""

    def is_available(
        self, source_id: str
    ) -> bool | None:  # pragma: no cover - protocol definition
        """Return ``False`` when the listing no longer exists.

        ``None`` means the availability could not be determined (network error,
        rate limiting, server error) and must not mark the listing as sold.
        """
        ...
