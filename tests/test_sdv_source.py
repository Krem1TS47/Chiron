import hashlib
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from chiron.db.base import Base
from chiron.db.models import SourceSnapshot
from chiron.ingestion.sdv_source import (
    ARCHIVE_REFRESH_DAYS,
    DATASETS,
    SourceIntegrityError,
    archive_files,
    download_asset,
    fetch_sources,
    files_to_archive,
    record_snapshots,
    resolve_assets,
    seasons_to_fetch,
)

SEASONS = [2026, 2027]


def _content(name: str) -> bytes:
    return f"parquet-bytes-for-{name}".encode()


def _release_payload(tag: str, template: str, overrides: dict | None = None) -> dict:
    assets = []
    for season in SEASONS:
        name = template.format(season=season)
        body = _content(name)
        asset = {
            "name": name,
            "size": len(body),
            "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
            "updated_at": "2026-11-30T20:10:48Z",
            "browser_download_url": f"https://downloads.test/{tag}/{name}",
        }
        asset.update((overrides or {}).get(name, {}))
        assets.append(asset)
    return {"tag_name": tag, "assets": assets}


def _api(overrides: dict | None = None, drop: str | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        tag = request.url.path.rsplit("/", 1)[-1]
        template = dict(DATASETS)[tag]
        payload = _release_payload(tag, template, overrides)
        if drop:
            payload["assets"] = [a for a in payload["assets"] if a["name"] != drop]
        return httpx.Response(200, json=payload)

    return httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handler))


def _downloader(tamper: str | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        body = _content(name)
        if name == tamper:
            body = body[:-1] + b"X"
        return httpx.Response(200, content=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def test_seasons_to_fetch_includes_history_before_last_season():
    assert seasons_to_fetch("2026-27", history=0) == [2026, 2027]
    assert seasons_to_fetch("2026-27", history=3) == [2023, 2024, 2025, 2026, 2027]


def test_resolve_assets_parses_digest_and_timestamp():
    assets = resolve_assets(_api(), SEASONS)
    assert len(assets) == len(DATASETS) * len(SEASONS)
    first = assets[0]
    assert first.name == "player_box_2026.parquet"
    assert first.expected_sha256 == hashlib.sha256(_content(first.name)).hexdigest()
    assert first.updated_at.year == 2026


def test_resolve_assets_missing_file_raises():
    with pytest.raises(SourceIntegrityError, match="nba_schedule_2027.parquet"):
        resolve_assets(_api(drop="nba_schedule_2027.parquet"), SEASONS)


def test_fetch_sources_verifies_and_writes_manifest(tmp_path):
    files = fetch_sources(SEASONS, tmp_path, api=_api(), downloader=_downloader())
    assert len(files) == len(DATASETS) * len(SEASONS)
    assert all(f.digest_verified for f in files)
    assert files[0].path.read_bytes() == _content(files[0].asset.name)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert {m["name"] for m in manifest} == {f.asset.name for f in files}
    assert manifest[0]["path"] == "espn_nba_player_boxscores/player_box_2026.parquet"


def test_download_rejects_sha_mismatch(tmp_path):
    asset = resolve_assets(_api(), SEASONS)[0]
    with pytest.raises(SourceIntegrityError, match="does not match published"):
        download_asset(_downloader(tamper=asset.name), asset, tmp_path)


def test_download_rejects_size_mismatch(tmp_path):
    name = "player_box_2026.parquet"
    asset = resolve_assets(_api({name: {"size": 1}}), SEASONS)[0]
    with pytest.raises(SourceIntegrityError, match="release lists 1"):
        download_asset(_downloader(), asset, tmp_path)


def test_download_without_published_digest_is_unverified(tmp_path):
    name = "player_box_2026.parquet"
    asset = resolve_assets(_api({name: {"digest": None}}), SEASONS)[0]
    result = download_asset(_downloader(), asset, tmp_path)
    assert result.digest_verified is False


def _files(tmp_path, tamper_content: dict | None = None):
    files = fetch_sources(SEASONS, tmp_path, api=_api(), downloader=_downloader())
    if not tamper_content:
        return files
    # Simulate a later run where upstream published new content for some files.
    from dataclasses import replace

    return [
        replace(f, sha256=tamper_content[f.asset.name]) if f.asset.name in tamper_content else f
        for f in files
    ]


def test_record_snapshots_dedupes_same_version(session, tmp_path):
    files = _files(tmp_path)
    record_snapshots(session, files, current_season=2027)
    record_snapshots(session, files, current_season=2027)
    snapshots = session.scalar(select(func.count()).select_from(SourceSnapshot))
    assert snapshots == len(DATASETS) * len(SEASONS)


def test_record_snapshots_current_season_update_is_normal(session, tmp_path):
    record_snapshots(session, _files(tmp_path), current_season=2027)
    updated = _files(tmp_path, {"player_box_2027.parquet": "b" * 64})
    rows = record_snapshots(session, updated, current_season=2027)
    new = next(r for r in rows if r.sha256 == "b" * 64)
    assert new.status == "downloaded"
    assert new.details["previous_sha256"] != "b" * 64


def test_record_snapshots_flags_past_season_republish(session, tmp_path):
    record_snapshots(session, _files(tmp_path), current_season=2027)
    republished = _files(tmp_path, {"player_box_2026.parquet": "c" * 64})
    rows = record_snapshots(session, republished, current_season=2027)
    new = next(r for r in rows if r.sha256 == "c" * 64)
    assert new.status == "republished"


def test_archive_new_and_near_expiry_versions_only(session, tmp_path):
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    files = _files(tmp_path / "raw")
    assert files_to_archive(session, files, now) == files  # nothing recorded yet

    rows = record_snapshots(session, files, current_season=2027)
    for row in rows:
        row.archived_at = now
    session.commit()
    assert files_to_archive(session, files, now + timedelta(days=1)) == []

    # A new upstream version is archived; an unchanged one is not.
    changed = _files(tmp_path / "raw", {"player_box_2027.parquet": "d" * 64})
    assert [f.asset.name for f in files_to_archive(session, changed, now)] == [
        "player_box_2027.parquet"
    ]

    # Unchanged files are archived again before their last copy expires.
    later = now + timedelta(days=ARCHIVE_REFRESH_DAYS + 1)
    assert files_to_archive(session, files, later) == files


def test_archive_files_copies_chosen_files_and_full_manifest(tmp_path):
    raw = tmp_path / "raw"
    files = _files(raw)
    archive = archive_files(files[:1], raw, tmp_path / "archive")
    copied = sorted(p.relative_to(archive).as_posix() for p in archive.rglob("*.parquet"))
    assert copied == ["espn_nba_player_boxscores/player_box_2026.parquet"]
    manifest = json.loads((archive / "manifest.json").read_text())
    assert len(manifest) == len(files)
