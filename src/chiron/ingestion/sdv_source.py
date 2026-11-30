"""Download and verify sportsdataverse NBA release files.

Each file's sha256 is checked against the digest GitHub publishes for the release
asset and every version is recorded in ``source_snapshots``. Each version is
copied to the archive directory the first time it is seen, and the workflow
uploads that as the run's artifact, so a later republish cannot silently replace
what was analyzed.
"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from chiron.config import compute_nba_season, get_settings, sdv_season
from chiron.db.models import SourceSnapshot

logger = logging.getLogger(__name__)

SDV_REPO = "sportsdataverse/sportsdataverse-data"
GITHUB_API = "https://api.github.com"

# (release tag, asset filename template)
DATASETS: tuple[tuple[str, str], ...] = (
    ("espn_nba_player_boxscores", "player_box_{season}.parquet"),
    ("espn_nba_schedules", "nba_schedule_{season}.parquet"),
)

DOWNLOAD_ATTEMPTS = 3
# Matches retention-days on the workflow's artifact upload.
ARTIFACT_RETENTION_DAYS = 90
ARCHIVE_REFRESH_DAYS = 80
_CHUNK = 1 << 20


class SourceIntegrityError(RuntimeError):
    """An upstream file is missing or does not match its published size/digest."""


@dataclass(frozen=True)
class ReleaseAsset:
    tag: str
    name: str
    season: int
    size: int
    expected_sha256: str | None
    updated_at: datetime | None
    url: str


@dataclass(frozen=True)
class DownloadedFile:
    asset: ReleaseAsset
    path: Path
    sha256: str
    size: int
    digest_verified: bool


def seasons_to_fetch(nba_season: str | None = None, history: int | None = None) -> list[int]:
    """The current season, last season and ``history`` seasons before it, oldest first."""
    settings = get_settings()
    current = sdv_season(nba_season or settings.nba_season or compute_nba_season())
    history = settings.history_seasons if history is None else history
    return list(range(current - 1 - history, current + 1))


def _parse_digest(digest: str | None) -> str | None:
    if not digest or not digest.startswith("sha256:"):
        return None
    return digest.removeprefix("sha256:").lower()


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def api_client(token: str | None = None) -> httpx.Client:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "chiron-pipeline",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=GITHUB_API, headers=headers, timeout=30)


def download_client() -> httpx.Client:
    # No credentials: downloads redirect to a separate storage host.
    return httpx.Client(
        headers={"User-Agent": "chiron-pipeline"},
        follow_redirects=True,
        timeout=httpx.Timeout(30, read=120),
    )


def resolve_assets(client: httpx.Client, seasons: list[int]) -> list[ReleaseAsset]:
    assets: list[ReleaseAsset] = []
    for tag, template in DATASETS:
        response = client.get(f"/repos/{SDV_REPO}/releases/tags/{tag}")
        response.raise_for_status()
        listed = {a["name"]: a for a in response.json().get("assets", [])}
        for season in seasons:
            name = template.format(season=season)
            raw = listed.get(name)
            if raw is None:
                raise SourceIntegrityError(f"{tag}/{name} is not published upstream")
            assets.append(
                ReleaseAsset(
                    tag=tag,
                    name=name,
                    season=season,
                    size=int(raw["size"]),
                    expected_sha256=_parse_digest(raw.get("digest")),
                    updated_at=_parse_timestamp(raw.get("updated_at")),
                    url=raw["browser_download_url"],
                )
            )
    return assets


def _stream_to_file(client: httpx.Client, url: str, path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with client.stream("GET", url) as response:
        response.raise_for_status()
        with path.open("wb") as f:
            for chunk in response.iter_bytes(_CHUNK):
                f.write(chunk)
                digest.update(chunk)
                size += len(chunk)
    return digest.hexdigest(), size


def download_asset(client: httpx.Client, asset: ReleaseAsset, dest_root: Path) -> DownloadedFile:
    path = dest_root / asset.tag / asset.name
    path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            sha256, size = _stream_to_file(client, asset.url, path)
            break
        except httpx.TransportError as exc:
            logger.warning(
                "Download %s attempt %s/%s failed: %s", asset.name, attempt, DOWNLOAD_ATTEMPTS, exc
            )
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            time.sleep(2 * attempt)

    if size != asset.size:
        raise SourceIntegrityError(
            f"{asset.tag}/{asset.name}: downloaded {size} bytes, release lists {asset.size}"
        )
    if asset.expected_sha256 is None:
        logger.warning("%s/%s has no published digest; sha256 not verified", asset.tag, asset.name)
    elif sha256 != asset.expected_sha256:
        raise SourceIntegrityError(
            f"{asset.tag}/{asset.name}: sha256 {sha256} does not match published "
            f"{asset.expected_sha256}"
        )

    logger.info("Downloaded %s/%s (%d bytes, sha256 %s)", asset.tag, asset.name, size, sha256[:12])
    return DownloadedFile(
        asset=asset,
        path=path,
        sha256=sha256,
        size=size,
        digest_verified=asset.expected_sha256 is not None,
    )


def write_manifest(files: list[DownloadedFile], dest_root: Path) -> Path:
    manifest = [
        {
            **{k: v for k, v in asdict(f.asset).items() if k != "updated_at"},
            "upstream_updated_at": f.asset.updated_at.isoformat() if f.asset.updated_at else None,
            "path": str(f.path.relative_to(dest_root)),
            "sha256": f.sha256,
            "size": f.size,
            "digest_verified": f.digest_verified,
        }
        for f in files
    ]
    path = dest_root / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return path


def fetch_sources(
    seasons: list[int],
    dest_root: Path,
    token: str | None = None,
    api: httpx.Client | None = None,
    downloader: httpx.Client | None = None,
) -> list[DownloadedFile]:
    api = api or api_client(token)
    downloader = downloader or download_client()
    assets = resolve_assets(api, seasons)
    dest_root.mkdir(parents=True, exist_ok=True)
    files = [download_asset(downloader, asset, dest_root) for asset in assets]
    write_manifest(files, dest_root)
    return files


def record_snapshots(
    session: Session, files: list[DownloadedFile], current_season: int
) -> list[SourceSnapshot]:
    """Insert new file versions and flag republished past-season files.

    A new sha256 for the current season is normal (daily updates). A new sha256
    for an earlier season means upstream rewrote history; it is recorded with
    status ``republished`` so the loader can refuse it unless it passes the
    no-row-loss guard.
    """
    now = datetime.now(timezone.utc)
    rows: list[SourceSnapshot] = []
    for f in files:
        existing = session.scalars(
            select(SourceSnapshot).where(
                SourceSnapshot.asset_name == f.asset.name,
                SourceSnapshot.sha256 == f.sha256,
            )
        ).first()
        if existing is not None:
            existing.last_seen_at = now
            rows.append(existing)
            continue

        previous = session.scalars(
            select(SourceSnapshot)
            .where(SourceSnapshot.asset_name == f.asset.name)
            .order_by(SourceSnapshot.id.desc())
        ).first()
        status = "downloaded"
        details: dict = {}
        if previous is not None:
            details["previous_sha256"] = previous.sha256
            if f.asset.season < current_season:
                status = "republished"
                logger.warning(
                    "%s changed upstream for completed season %s (was %s, now %s)",
                    f.asset.name,
                    f.asset.season,
                    previous.sha256[:12],
                    f.sha256[:12],
                )

        row = SourceSnapshot(
            release_tag=f.asset.tag,
            asset_name=f.asset.name,
            season=f.asset.season,
            sha256=f.sha256,
            size_bytes=f.size,
            upstream_updated_at=f.asset.updated_at,
            digest_verified=f.digest_verified,
            status=status,
            first_seen_at=now,
            last_seen_at=now,
            details=details or None,
        )
        session.add(row)
        rows.append(row)
    session.commit()
    return rows


def files_to_archive(
    session: Session, files: list[DownloadedFile], now: datetime
) -> list[DownloadedFile]:
    """Versions never archived, or whose last archive is near the artifact expiry.

    Workflow artifacts expire after ARTIFACT_RETENTION_DAYS, so a version that
    never changes (a finished season) is archived again before its copy expires.
    """
    keys = [(f.asset.name, f.sha256) for f in files]
    rows = session.execute(
        select(SourceSnapshot.asset_name, SourceSnapshot.sha256, SourceSnapshot.archived_at).where(
            tuple_(SourceSnapshot.asset_name, SourceSnapshot.sha256).in_(keys)
        )
    ).all()
    archived = {(name, sha): at for name, sha, at in rows}
    due = now - timedelta(days=ARCHIVE_REFRESH_DAYS)
    chosen = []
    for f in files:
        last = archived.get((f.asset.name, f.sha256))
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)  # SQLite drops tzinfo
        if last is None or last < due:
            chosen.append(f)
    return chosen


def archive_files(files: list[DownloadedFile], raw_root: Path, archive_root: Path) -> Path:
    """Copy ``files`` and the run's full manifest into ``archive_root``.

    The manifest still lists every file the run used, so files not copied here
    are found by sha256 in an earlier run's archive.
    """
    archive_root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(raw_root / "manifest.json", archive_root / "manifest.json")
    for f in files:
        target = archive_root / f.path.relative_to(raw_root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f.path, target)
    return archive_root


def _annotate_error(message: str) -> None:
    logger.error(message)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::error::{message}")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Download and verify sportsdataverse NBA files")
    parser.add_argument("--dest", type=Path, default=None, help="Raw download directory")
    parser.add_argument("--season", type=int, action="append", help="sportsdataverse season year")
    parser.add_argument("--no-db", action="store_true", help="Skip recording source_snapshots")
    args = parser.parse_args()

    settings = get_settings()
    seasons = sorted(args.season) if args.season else seasons_to_fetch(settings.nba_season)
    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = args.dest or Path(settings.raw_data_dir) / run_date
    archive = Path(settings.archive_dir) / run_date

    try:
        files = fetch_sources(seasons, dest, token=settings.github_token or None)
    except (SourceIntegrityError, httpx.HTTPError) as exc:
        _annotate_error(f"sportsdataverse fetch failed: {exc}")
        sys.exit(1)

    if args.no_db:
        chosen = files  # Without the database there is no archive history.
        archive_files(chosen, dest, archive)
    else:
        from chiron.db.session import get_session_factory

        session = get_session_factory()()
        try:
            now = datetime.now(timezone.utc)
            chosen = files_to_archive(session, files, now)
            archive_files(chosen, dest, archive)
            rows = record_snapshots(session, files, current_season=max(seasons))
            names = {(f.asset.name, f.sha256) for f in chosen}
            for row in rows:
                if (row.asset_name, row.sha256) in names:
                    row.archived_at = now
            session.commit()
        finally:
            session.close()

    logger.info("Fetched %d files for seasons %s into %s", len(files), seasons, dest)
    logger.info("Archived %d file versions into %s", len(chosen), archive)


if __name__ == "__main__":
    main()
