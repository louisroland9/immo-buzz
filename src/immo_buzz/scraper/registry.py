"""Registry of the available listing sources.

Adding a platform means writing a :class:`ListingSource` and registering its
factory here: the pipeline and the CLI pick it up without other changes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

import httpx

from immo_buzz.config import Settings
from immo_buzz.scraper.areas import SearchArea
from immo_buzz.scraper.base import ListingSource, SourceBlockedError
from immo_buzz.scraper.bienici import BieniciSource

logger = logging.getLogger(__name__)

SourceFactory = Callable[[Settings, SearchArea], ListingSource]


def _build_bienici(settings: Settings, area: SearchArea) -> ListingSource:
    return BieniciSource.from_area(area, request_delay_s=settings.request_delay_s)


SOURCES: dict[str, SourceFactory] = {
    "bienici": _build_bienici,
}


def validate_source_names(names: Sequence[str]) -> list[str]:
    """Return ``names`` deduplicated, or raise :class:`ValueError` if unknown."""
    unknown = [name for name in names if name not in SOURCES]
    if unknown:
        raise ValueError(
            f"unknown source(s): {', '.join(unknown)} "
            f"(available: {', '.join(sorted(SOURCES))})"
        )
    if not names:
        raise ValueError("at least one source is required")
    return list(dict.fromkeys(names))


def build_sources(
    names: Sequence[str],
    settings: Settings,
    area: SearchArea,
    *,
    registry: dict[str, SourceFactory] | None = None,
) -> tuple[list[ListingSource], dict[str, str]]:
    """Build the requested sources for ``area``.

    A source whose setup fails (network error, anti-bot, unresolved zones) is
    skipped and reported in the returned ``{name: reason}`` mapping, so one
    platform being down never prevents the others from running.
    """
    factories = registry if registry is not None else SOURCES
    sources: list[ListingSource] = []
    failures: dict[str, str] = {}
    for name in names:
        try:
            sources.append(factories[name](settings, area))
        except (httpx.HTTPError, SourceBlockedError, ValueError) as exc:
            logger.warning("source %s could not be set up: %s", name, exc)
            failures[name] = str(exc)
    return sources, failures
