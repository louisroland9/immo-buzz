"""Tests for the command line source selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from immo_buzz import cli
from immo_buzz.config import Settings
from immo_buzz.scraper.areas import SearchArea
from immo_buzz.scraper.geocoding import GeoPoint

AREA = SearchArea(center=GeoPoint(50.6310, 3.0468), radius_km=5.0, label="Lille")


def test_unknown_source_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--sources", "bienici,nope", "--dry-run"])

    assert exc_info.value.code == 2
    assert "unknown source(s): nope" in capsys.readouterr().err


def test_run_fails_when_no_source_can_be_set_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "resolve_area", lambda _settings: AREA)
    monkeypatch.setattr(
        cli,
        "build_sources",
        lambda _names, _settings, _area: ([], {"bienici": "unreachable"}),
    )
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'cli.db'}")

    assert cli.run(settings, dry_run=True) == 1
    assert "Source bienici en echec : unreachable" in capsys.readouterr().out
