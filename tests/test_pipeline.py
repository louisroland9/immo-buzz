"""Integration tests for the pipeline workflow."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlmodel import Session

from immo_buzz.config import Settings
from immo_buzz.db import count_listings, list_unsold_listings, make_engine
from immo_buzz.db.models import PropertyType
from immo_buzz.engine import evaluate
from immo_buzz.pipeline import (
    Pipeline,
    PipelineResult,
    build_listing_create,
    collect_raw_listings,
    format_result,
)
from immo_buzz.scraper.areas import SearchArea
from immo_buzz.scraper.base import RawListing, SourceBlockedError
from immo_buzz.scraper.geocoding import GeoPoint


class StubSource:
    """In-memory source returning two pages then stopping."""

    name = "stub"

    def __init__(self, pages: list[list[RawListing]], name: str = "stub") -> None:
        self._pages = pages
        self.name = name
        self.calls = 0

    def close(self) -> None:
        return None

    def fetch(self, *, page: int, page_size: int) -> list[RawListing]:
        del page_size  # unused by the stub, kept for protocol compatibility
        self.calls += 1
        if page >= len(self._pages):
            return []
        return self._pages[page]

    def iter_listings(self, *, max_pages: int, page_size: int) -> list[RawListing]:
        """Walk the stubbed pages once and drop the listings already seen."""
        seen: set[str] = set()
        collected: list[RawListing] = []
        for page in range(max_pages):
            for raw in self.fetch(page=page, page_size=page_size):
                if raw.source_id in seen:
                    continue
                seen.add(raw.source_id)
                collected.append(raw)
        return collected


class AvailabilityStubSource(StubSource):
    """Stub source exposing the optional availability checker capability."""

    def __init__(
        self,
        pages: list[list[RawListing]],
        availability: dict[str, bool | None],
        name: str = "stub",
    ) -> None:
        super().__init__(pages, name)
        self._availability = availability

    def is_available(self, source_id: str) -> bool | None:
        return self._availability.get(source_id)


class FailingSource(StubSource):
    """Stub source whose collection fails with the given exception."""

    def __init__(self, error: Exception, name: str = "broken") -> None:
        super().__init__([], name)
        self._error = error
        self.availability_checks = 0

    def iter_listings(self, *, max_pages: int, page_size: int) -> list[RawListing]:
        del max_pages, page_size
        raise self._error

    def is_available(self, source_id: str) -> bool | None:
        del source_id
        self.availability_checks += 1
        return False


def raw_flat(source_id: str, price: float, surface: float) -> RawListing:
    return RawListing(
        source="stub",
        source_id=source_id,
        title="Appartement T2",
        property_type=PropertyType.FLAT,
        price=price,
        surface=surface,
        city="Lille",
        url=f"https://example.test/{source_id}",
        description="Appartement refait a neuf.",
        energy_class="C",
    )


def raw_parking(
    source_id: str, price: float = 9_000.0, source: str = "stub"
) -> RawListing:
    return RawListing(
        source=source,
        source_id=source_id,
        title="Place de parking",
        property_type=PropertyType.PARKING,
        price=price,
        surface=None,
        city="Lille",
        url=f"https://example.test/{source_id}",
        description="Place de parking securisee.",
    )


def test_pipeline_keeps_only_high_yield_and_persists(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'pipeline.db'}",
        min_yield_pct=8.0,
        max_yield_pct=20.0,
        page_size=100,
        max_pages=2,
        request_delay_s=0.0,
    )
    source = StubSource(
        pages=[
            [
                raw_parking("cheap"),
                raw_flat("expensive", 200_000.0, 50.0),
            ],
            [raw_parking("cheap")],
        ]
    )
    pipeline = Pipeline([source], settings)
    result = pipeline.run()

    assert result.fetched == 2
    assert result.evaluated == 2
    assert result.kept == 1
    assert result.created == 1
    assert result.created_listings[0].source_id == "cheap"

    engine = make_engine(settings.database_url)
    with Session(engine) as session:
        assert count_listings(session) == 1


def test_pipeline_marks_disappeared_listing_as_sold(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'sold.db'}",
        min_yield_pct=8.0,
        max_pages=1,
    )
    first_source = AvailabilityStubSource([[raw_parking("cheap")]], {})
    assert Pipeline([first_source], settings).run().created == 1

    second_source = AvailabilityStubSource([], {"cheap": False})
    result = Pipeline([second_source], settings).run()

    assert result.marked_sold == 1
    engine = make_engine(settings.database_url)
    with Session(engine) as session:
        assert list_unsold_listings(session) == []


def test_pipeline_keeps_listing_when_availability_is_unknown(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'unknown.db'}",
        min_yield_pct=8.0,
        max_pages=1,
    )
    first_source = AvailabilityStubSource([[raw_parking("cheap")]], {})
    assert Pipeline([first_source], settings).run().created == 1

    second_source = AvailabilityStubSource([], {"cheap": None})
    result = Pipeline([second_source], settings).run()

    assert result.marked_sold == 0
    engine = make_engine(settings.database_url)
    with Session(engine) as session:
        assert [item.source_id for item in list_unsold_listings(session)] == ["cheap"]


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    database_url = f"sqlite:///{tmp_path / 'dry.db'}"
    settings = Settings(database_url=database_url, min_yield_pct=8.0)
    source = StubSource(pages=[[raw_parking("cheap")]])
    result = Pipeline([source], settings).run(dry_run=True)

    assert result.kept == 1
    assert result.created == 0
    assert not Path(tmp_path / "dry.db").exists()


def test_pipeline_deduplicates_across_pages(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'dedupe.db'}",
        min_yield_pct=8.0,
        max_pages=2,
    )
    source = StubSource(
        pages=[
            [raw_parking("a"), raw_parking("b")],
            [raw_parking("a")],
        ]
    )
    collected = collect_raw_listings(source, max_pages=2, page_size=100)
    assert [listing.source_id for listing in collected] == ["a", "b"]

    result = Pipeline([source], settings).run(dry_run=True)
    assert result.fetched == 2


def test_pipeline_drops_listings_outside_the_search_area(tmp_path: Path) -> None:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'area.db'}")
    inside = raw_parking("inside").model_copy(
        update={"latitude": 50.632, "longitude": 3.06}
    )
    outside = raw_parking("outside").model_copy(
        update={"latitude": 48.8566, "longitude": 2.3522}
    )
    unknown = raw_parking("unknown")
    area = SearchArea(center=GeoPoint(50.6310, 3.0468), radius_km=5.0)

    source = StubSource(pages=[[inside, outside, unknown]])
    result = Pipeline([source], settings, area=area).run(dry_run=True)

    assert result.fetched == 2
    assert result.kept == 2


def test_build_listing_create_projects_evaluation() -> None:
    listing = raw_flat("x", 60_000.0, 25.0)
    payload = build_listing_create(listing, evaluate(listing))
    assert payload.estimated_gross_yield == pytest.approx(8.33)
    assert payload.estimated_net_yield is not None
    assert payload.estimated_net_yield < payload.estimated_gross_yield
    assert payload.estimated_property_tax == pytest.approx(60_000 * 0.0080)
    assert payload.property_tax is None
    assert payload.estimated_condo_fees == pytest.approx(1.8 * 25 * 12)
    assert payload.detected_condition == "bon"
    assert payload.source_id == "x"
    assert payload.total_cost == pytest.approx(64_800.0)
    assert payload.energy_class == "C"


def test_build_listing_create_persists_declared_property_tax() -> None:
    listing = raw_flat("z", 60_000.0, 25.0).model_copy(update={"property_tax": 436.0})
    payload = build_listing_create(listing, evaluate(listing))
    assert payload.property_tax == 436.0
    assert payload.estimated_property_tax == pytest.approx(60_000 * 0.0080)


def test_build_listing_create_persists_declared_monthly_rent() -> None:
    listing = raw_flat("r", 60_000.0, 25.0).model_copy(update={"monthly_rent": 712.0})
    payload = build_listing_create(listing, evaluate(listing))
    assert payload.monthly_rent == 712.0
    # Lille flat 25 m2 -> tier 0, 18.0 EUR/m2 -> 450 EUR estimate.
    assert payload.estimated_monthly_rent == pytest.approx(450.0)


def test_build_listing_create_persists_text_signals() -> None:
    listing = raw_flat("y", 60_000.0, 25.0).model_copy(
        update={
            "description": "Travaux a prevoir : renovation interieure",
            "energy_class": "F",
            "works_signalled": True,
        }
    )
    payload = build_listing_create(listing, evaluate(listing))
    assert payload.description == "Travaux a prevoir : renovation interieure"
    assert payload.energy_class == "F"
    assert payload.works_signalled is True


def test_build_listing_create_persists_coordinates() -> None:
    listing = raw_flat("geo", 60_000.0, 25.0).model_copy(
        update={"latitude": 50.632, "longitude": 3.06}
    )
    payload = build_listing_create(listing, evaluate(listing))
    assert payload.latitude == 50.632
    assert payload.longitude == 3.06


def test_pipeline_merges_several_sources(tmp_path: Path) -> None:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'multi.db'}")
    first = StubSource(pages=[[raw_parking("1", source="alpha")]], name="alpha")
    second = StubSource(
        pages=[[raw_parking("1", source="beta"), raw_parking("2", source="beta")]],
        name="beta",
    )

    result = Pipeline([first, second], settings).run()

    assert result.fetched == 3
    assert result.fetched_by_source == {"alpha": 1, "beta": 2}
    assert result.created == 3
    assert result.failed_sources == {}


@pytest.mark.parametrize(
    "error",
    [SourceBlockedError("datadome challenge"), httpx.ConnectError("unreachable")],
)
def test_pipeline_isolates_a_failing_source(tmp_path: Path, error: Exception) -> None:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'isolated.db'}")
    healthy = StubSource(pages=[[raw_parking("ok")]], name="healthy")
    broken = FailingSource(error)

    result = Pipeline([broken, healthy], settings).run()

    assert result.fetched_by_source == {"healthy": 1}
    assert set(result.failed_sources) == {"broken"}
    assert result.created == 1
    # The failing source is not asked about availability during this run.
    assert broken.availability_checks == 0


def test_pipeline_marks_sold_per_source(tmp_path: Path) -> None:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'sold.db'}")
    alpha = AvailabilityStubSource(
        pages=[[raw_parking("same", source="alpha")]],
        availability={"same": False},
        name="alpha",
    )
    beta = AvailabilityStubSource(
        pages=[[raw_parking("same", source="beta")]],
        availability={"same": True},
        name="beta",
    )

    result = Pipeline([alpha, beta], settings).run()

    assert result.marked_sold == 1
    engine = make_engine(settings.database_url)
    with Session(engine) as session:
        assert [item.source for item in list_unsold_listings(session)] == ["beta"]


def test_pipeline_requires_a_source() -> None:
    with pytest.raises(ValueError):
        Pipeline([], Settings())


def test_format_result_reports_each_source() -> None:
    result = PipelineResult(
        fetched_by_source={"bienici": 12}, failed_sources={"pap": "blocked"}
    )

    text = format_result(result, 8.0)

    assert "Source bienici : 12 annonces" in text
    assert "Source pap en echec : blocked" in text
