"""End-to-end workflow: fetch, evaluate, filter and persist."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx
from sqlmodel import Session

from immo_buzz.config import Settings, load_settings
from immo_buzz.db import (
    ListingCreate,
    ListingRead,
    init_db,
    list_unsold_listings,
    make_engine,
    mark_listing_sold,
    upsert_listing,
)
from immo_buzz.engine import Evaluation, evaluate
from immo_buzz.scraper.areas import SearchArea, resolve_search_area
from immo_buzz.scraper.base import (
    ListingAvailabilityChecker,
    ListingSource,
    RawListing,
    SourceBlockedError,
)
from immo_buzz.scraper.geocoding import GeoResolver

logger = logging.getLogger(__name__)


@dataclass
class PipelineResult:
    """Aggregated counters produced by a pipeline run."""

    fetched: int = 0
    evaluated: int = 0
    kept: int = 0
    created: int = 0
    updated: int = 0
    rejected: int = 0
    marked_sold: int = 0
    created_listings: list[ListingRead] = field(default_factory=list)
    # Listings kept per source, after the search area filter.
    fetched_by_source: dict[str, int] = field(default_factory=dict)
    # Sources that failed (network error, anti-bot), with the reason.
    failed_sources: dict[str, str] = field(default_factory=dict)


def collect_raw_listings(
    source: ListingSource, max_pages: int, page_size: int
) -> list[RawListing]:
    """Collect listings across the source search areas, deduplicated.

    ``max_pages`` is the number of pages walked *per search area* (e.g. per
    commune), not a global budget, so a commune is never hidden by the recent
    ads of another one.
    """
    return source.iter_listings(max_pages=max_pages, page_size=page_size)


class Pipeline:
    """Orchestrate the scraping, scoring and storage steps."""

    def __init__(
        self,
        sources: Sequence[ListingSource],
        settings: Settings | None = None,
        *,
        area: SearchArea | None = None,
    ) -> None:
        if not sources:
            raise ValueError("at least one source is required")
        self.sources = list(sources)
        self.settings = settings or load_settings()
        self.area = area

    def _collect(self, source: ListingSource, max_pages: int) -> list[RawListing]:
        listings = collect_raw_listings(source, max_pages, self.settings.page_size)
        if self.area is None:
            return listings
        return [raw for raw in listings if self.area.contains_listing(raw)]

    def _iter_raw_listings(
        self, max_pages: int, result: PipelineResult
    ) -> list[RawListing]:
        """Collect every source in turn, isolating the failing ones."""
        collected: list[RawListing] = []
        for source in self.sources:
            try:
                listings = self._collect(source, max_pages)
            except (httpx.HTTPError, SourceBlockedError) as exc:
                logger.warning("source %s failed: %s", source.name, exc)
                result.failed_sources[source.name] = str(exc) or type(exc).__name__
                continue
            result.fetched_by_source[source.name] = len(listings)
            logger.info("%s: fetched %s raw listings", source.name, len(listings))
            collected.extend(listings)
        return collected

    def _mark_sold_listings(self, session: Session, result: PipelineResult) -> int:
        """Mark known listings whose source URL no longer exists as sold.

        Sources that failed during this run are skipped: their availability
        checks would fail as well and only waste requests.
        """
        marked = 0
        for source in self.sources:
            if source.name in result.failed_sources:
                continue
            if not isinstance(source, ListingAvailabilityChecker):
                continue
            for listing in list_unsold_listings(session, source=source.name):
                if source.is_available(listing.source_id) is False:
                    marked += int(mark_listing_sold(session, listing))
                    logger.info(
                        "%s: listing %s is no longer available",
                        source.name,
                        listing.source_id,
                    )
        return marked

    def run(
        self, *, max_pages: int | None = None, dry_run: bool = False
    ) -> PipelineResult:
        """Execute the whole workflow and return aggregated counters."""
        pages = max_pages if max_pages is not None else self.settings.max_pages
        result = PipelineResult()
        raw_listings = self._iter_raw_listings(pages, result)
        result.fetched = len(raw_listings)
        logger.info("fetched %s raw listings", result.fetched)

        high_potential: list[tuple[RawListing, Evaluation]] = []
        for raw in raw_listings:
            evaluation = evaluate(
                raw,
                min_yield_pct=self.settings.min_yield_pct,
                max_yield_pct=self.settings.max_yield_pct,
                min_plausible_price=self.settings.min_plausible_price,
                min_price_per_m2=self.settings.min_price_per_m2,
                notary_fee_rate=self.settings.notary_fee_rate,
                management_fee_rate=self.settings.management_fee_rate,
                vacancy_rate=self.settings.vacancy_rate,
            )
            result.evaluated += 1
            if evaluation.rejection_reason is not None:
                result.rejected += 1
            if evaluation.is_high_potential:
                high_potential.append((raw, evaluation))

        result.kept = len(high_potential)
        logger.info(
            "kept %s listings with a yield >= %.1f%%",
            result.kept,
            self.settings.min_yield_pct,
        )

        if dry_run:
            return result

        engine = make_engine(self.settings.database_url)
        init_db(engine)
        with Session(engine) as session:
            for raw, evaluation in high_potential:
                listing, created = upsert_listing(
                    session, build_listing_create(raw, evaluation)
                )
                result.created += int(created)
                result.updated += int(not created)
                if created:
                    # Snapshot the row while the session is still open, so the
                    # result can be rendered after the session is closed.
                    result.created_listings.append(ListingRead.model_validate(listing))
            result.marked_sold = self._mark_sold_listings(session, result)
        return result


def build_listing_create(raw: RawListing, evaluation: Evaluation) -> ListingCreate:
    """Turn a raw listing and its evaluation into a persistence payload."""
    return ListingCreate(
        source=raw.source,
        source_id=raw.source_id,
        title=raw.title,
        property_type=raw.property_type,
        price=raw.price,
        surface=raw.surface,
        city=raw.city,
        postal_code=raw.postal_code,
        district=raw.district,
        url=raw.url,
        latitude=raw.latitude,
        longitude=raw.longitude,
        description=raw.description,
        energy_class=raw.energy_class,
        works_signalled=raw.works_signalled,
        detected_condition=evaluation.condition.value,
        estimated_monthly_rent=round(evaluation.estimated_monthly_rent, 2),
        monthly_rent=raw.monthly_rent,
        estimated_works_cost=round(evaluation.works_cost, 2),
        total_cost=round(evaluation.total_cost, 2),
        estimated_gross_yield=round(evaluation.gross_yield_pct, 2),
        estimated_net_yield=round(evaluation.net_yield_pct, 2),
        estimated_property_tax=round(evaluation.estimated_property_tax, 2),
        property_tax=raw.property_tax,
        estimated_condo_fees=round(evaluation.condo_fees_annual, 2),
        published_at=raw.published_at,
    )


def format_result(result: PipelineResult, min_yield_pct: float) -> str:
    """Render a short human readable summary."""
    lines = [
        f"Source {name} : {count} annonces"
        for name, count in result.fetched_by_source.items()
    ]
    lines += [
        f"Source {name} en echec : {reason}"
        for name, reason in result.failed_sources.items()
    ]
    lines += [
        f"Annonces analysees : {result.evaluated}",
        f"Rejetees (donnees inexploitables) : {result.rejected}",
        f"Retenues (rendement >= {min_yield_pct:.1f}%) : {result.kept}",
        f"Nouvelles en base : {result.created}",
        f"Mises a jour : {result.updated}",
        f"Marquees vendues : {result.marked_sold}",
    ]
    for listing in result.created_listings[:10]:
        lines.append(
            f"  - {listing.estimated_gross_yield:.1f}% brut / "
            f"{listing.estimated_net_yield:.1f}% net | {listing.city} | "
            f"{listing.price:.0f} EUR | {listing.title[:60]} | {listing.url}"
        )
    return "\n".join(lines)


def resolve_area(
    settings: Settings,
    city: str | None = None,
    radius_km: float | None = None,
) -> SearchArea:
    """Geocode the search city and list the communes inside the radius."""
    city_name = city or settings.city
    radius = radius_km if radius_km is not None else settings.radius_km
    resolver = GeoResolver(request_delay_s=settings.request_delay_s)
    try:
        return resolve_search_area(city_name, radius, resolver)
    finally:
        resolver.close()
