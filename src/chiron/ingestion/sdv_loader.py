"""Validate sportsdataverse files and load them into the Neon mirror tables.

A season's three files (player box, play-by-play, schedule) load together in one
transaction: every row for that season is replaced only if all checks pass, so
the API, CV and training always read the last good copy. Rejected loads leave
the mirror untouched and fail the run.
"""

import argparse
import json
import logging
import os
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from chiron.config import get_settings
from chiron.db.models import (
    DataQualityCheck,
    SdvPlayerBox,
    SdvSchedule,
    SdvShot,
    SourceSnapshot,
)
from chiron.ingestion.sdv_domain import mirror_lineage, record_chunks, sync_domain
from chiron.ingestion.sdv_source import DownloadedFile, ReleaseAsset, record_snapshots
from chiron.ingestion.utils import update_pipeline_metadata
from chiron.ingestion.validation import (
    ERROR,
    NBA_TEAM_IDS,
    WARNING,
    ValidationReport,
    check_schema,
    validate_player_box,
    validate_schedule,
    validate_shots,
)

logger = logging.getLogger(__name__)

# Regular season, playoffs, play-in. Preseason (1) and All-Star games are excluded.
OFFICIAL_SEASON_TYPES = (2, 3, 5)

DATASET_BY_TAG = {
    "espn_nba_player_boxscores": "player_box",
    "espn_nba_pbp": "shots",
    "espn_nba_schedules": "schedule",
}

MAX_TOTAL_ROW_DROP = 0.005

RAW_SCHEDULE_COLUMNS = {
    "game_id": "int",
    "season": "int",
    "season_type": "int",
    "game_date": "date",
    "date": "str",
    "status_type_completed": "bool",
    "home_id": "int",
    "home_abbreviation": "str",
    "away_id": "int",
    "away_abbreviation": "str",
    "home_score": "num",
    "away_score": "num",
}

RAW_BOX_COLUMNS = {
    "game_id": "int",
    "season": "int",
    "season_type": "int",
    "game_date": "date",
    "athlete_id": "int",
    "athlete_display_name": "str",
    "team_id": "int",
    "team_abbreviation": "str",
    "opponent_team_id": "int",
    "home_away": "str",
    "athlete_position_abbreviation": "str",
    "starter": "bool",
    "did_not_play": "bool",
    "minutes": "num",
    "points": "num",
    "field_goals_made": "num",
    "field_goals_attempted": "num",
    "three_point_field_goals_made": "num",
    "three_point_field_goals_attempted": "num",
    "free_throws_made": "num",
    "free_throws_attempted": "num",
    "offensive_rebounds": "num",
    "defensive_rebounds": "num",
    "rebounds": "num",
    "assists": "num",
    "steals": "num",
    "blocks": "num",
    "turnovers": "num",
    "fouls": "num",
    "plus_minus": "str",
}

RAW_PBP_COLUMNS = {
    "game_id": "int",
    "season": "int",
    "season_type": "int",
    "id": "int",
    "sequence_number": "int",
    "period": "int",
    "clock_minutes": "int",
    "clock_seconds": "num",
    "athlete_id_1": "int",
    "team_id": "int",
    "type_text": "str",
    "shooting_play": "bool",
    "scoring_play": "bool",
    "score_value": "int",
    "coordinate_x_raw": "num",
    "coordinate_y_raw": "num",
}

_BOX_RENAMES = {
    "athlete_display_name": "athlete_name",
    "athlete_position_abbreviation": "position",
    "field_goals_made": "fg_made",
    "field_goals_attempted": "fg_attempted",
    "three_point_field_goals_made": "fg3_made",
    "three_point_field_goals_attempted": "fg3_attempted",
    "free_throws_made": "ft_made",
    "free_throws_attempted": "ft_attempted",
}

_BOX_INT_COLUMNS = (
    "points",
    "fg_made",
    "fg_attempted",
    "fg3_made",
    "fg3_attempted",
    "ft_made",
    "ft_attempted",
    "offensive_rebounds",
    "defensive_rebounds",
    "rebounds",
    "assists",
    "steals",
    "blocks",
    "turnovers",
    "fouls",
    "plus_minus",
)


class LoadRejected(RuntimeError):
    """A season failed validation; nothing was written to the mirror."""


@dataclass
class SeasonFiles:
    season: int
    snapshots: dict[str, SourceSnapshot] = field(default_factory=dict)
    paths: dict[str, Path] = field(default_factory=dict)
    staged: dict[str, pd.DataFrame] = field(default_factory=dict)


@dataclass
class SeasonResult:
    season: int
    status: str  # loaded | skipped_unchanged | rejected
    report: ValidationReport
    rows: dict[str, int] = field(default_factory=dict)


def read_parquet_checked(
    report: ValidationReport, dataset: str, path: Path, required: dict[str, str]
) -> pd.DataFrame | None:
    """Read only the needed columns after checking the file's structure."""
    names = set(pq.read_schema(path).names)
    missing = sorted(set(required) - names)
    if missing:
        report.add(dataset, "schema", False, ERROR, f"missing: {', '.join(missing)}")
        return None
    df = pd.read_parquet(path, columns=list(required))
    if not check_schema(report, dataset, df, required):
        return None
    return df


def transform_schedule(raw: pd.DataFrame) -> pd.DataFrame:
    official = raw[
        raw["season_type"].isin(OFFICIAL_SEASON_TYPES)
        & raw["home_id"].isin(NBA_TEAM_IDS)
        & raw["away_id"].isin(NBA_TEAM_IDS)
    ]
    df = pd.DataFrame(
        {
            "game_id": official["game_id"].astype("int64"),
            "season": official["season"].astype("int64"),
            "season_type": official["season_type"].astype("int64"),
            "game_date": official["game_date"],
            "start_time": pd.to_datetime(official["date"], utc=True, errors="coerce"),
            "completed": official["status_type_completed"].astype(bool),
            "home_team_id": official["home_id"].astype("int64"),
            "home_abbreviation": official["home_abbreviation"],
            "away_team_id": official["away_id"].astype("int64"),
            "away_abbreviation": official["away_abbreviation"],
            "home_score": official["home_score"].astype("Int64"),
            "away_score": official["away_score"].astype("Int64"),
        }
    )
    # Unplayed games carry placeholder 0-0 scores.
    df.loc[~df["completed"], ["home_score", "away_score"]] = pd.NA
    return df.reset_index(drop=True)


def transform_box(raw: pd.DataFrame, official_game_ids: set[int]) -> tuple[pd.DataFrame, int]:
    """Official games only; rows without a player are dropped and counted."""
    df = raw[raw["game_id"].isin(official_game_ids)]
    no_athlete = int(df["athlete_id"].isna().sum())
    df = df[df["athlete_id"].notna()].rename(columns=_BOX_RENAMES).copy()
    df["plus_minus"] = pd.to_numeric(df["plus_minus"], errors="coerce")
    for col in ("game_id", "season", "season_type", "athlete_id", "team_id", "opponent_team_id"):
        df[col] = df[col].astype("int64")
    for col in _BOX_INT_COLUMNS:
        df[col] = df[col].round().astype("Int64")
    df["did_not_play"] = df["did_not_play"].fillna(False).astype(bool)
    return df.reset_index(drop=True), no_athlete


def transform_shots(raw: pd.DataFrame, official_game_ids: set[int]) -> pd.DataFrame:
    shots = raw[
        raw["game_id"].isin(official_game_ids)
        & raw["shooting_play"].fillna(False)
        & ~raw["type_text"].str.contains("Free Throw", na=False)
    ]
    df = pd.DataFrame(
        {
            "season": shots["season"].astype("int64"),
            "season_type": shots["season_type"].astype("int64"),
            "game_id": shots["game_id"].astype("int64"),
            "play_id": shots["id"].astype("int64"),
            "sequence_number": shots["sequence_number"].astype("Int64"),
            "period": shots["period"].astype("Int64"),
            "clock_minutes": shots["clock_minutes"].astype("Int64"),
            "clock_seconds": shots["clock_seconds"],
            "athlete_id": shots["athlete_id_1"].astype("Int64"),
            "team_id": shots["team_id"].astype("Int64"),
            "shot_type": shots["type_text"],
            "made": shots["scoring_play"].fillna(False).astype(bool),
            "score_value": shots["score_value"].astype("Int64"),
            "x_raw": shots["coordinate_x_raw"],
            "y_raw": shots["coordinate_y_raw"],
        }
    )
    return df.reset_index(drop=True)


def _existing_counts(session: Session, model, season: int) -> pd.Series:
    rows = session.execute(
        select(model.game_id, func.count()).where(model.season == season).group_by(model.game_id)
    ).all()
    return pd.Series({game_id: count for game_id, count in rows}, dtype="int64")


def check_no_row_loss(
    report: ValidationReport, dataset: str, existing: pd.Series, new: pd.Series
) -> None:
    """Reject a reload that drops games or a noticeable share of rows already mirrored."""
    if existing.empty:
        report.add(dataset, "no_row_loss", True, ERROR, previous_rows=0)
        return
    lost = sorted(set(existing.index) - set(new.index))
    previous_total, new_total = int(existing.sum()), int(new.sum())
    drop = (previous_total - new_total) / previous_total if previous_total else 0.0
    if lost or drop > MAX_TOTAL_ROW_DROP:
        parts = []
        if lost:
            parts.append(f"{len(lost)} previously loaded games missing: {lost[:10]}")
        if drop > MAX_TOTAL_ROW_DROP:
            parts.append(f"rows fell {previous_total} -> {new_total} ({drop:.1%})")
        report.add(
            dataset,
            "no_row_loss",
            False,
            ERROR,
            "; ".join(parts),
            previous_rows=previous_total,
            new_rows=new_total,
            lost_games=len(lost),
        )
        return
    aligned = new.reindex(existing.index).fillna(0)
    shrunk = existing[aligned < existing].index
    detail = f"{len(shrunk)} games have fewer rows than before: {list(shrunk[:10])}"
    report.add(
        dataset,
        "no_row_loss",
        shrunk.empty,
        WARNING,
        detail if len(shrunk) else "",
        previous_rows=previous_total,
        new_rows=new_total,
    )


def _records(df: pd.DataFrame, snapshot_id: int) -> Iterator[list[dict]]:
    return record_chunks(df, snapshot_id=snapshot_id)


def _replace_season(session: Session, model, season: int, df: pd.DataFrame, snapshot_id: int):
    session.execute(delete(model).where(model.season == season))
    for records in _records(df, snapshot_id):
        session.execute(insert(model), records)


def _record_checks(
    session: Session, run_id: str, season: int, files: SeasonFiles, report: ValidationReport
) -> None:
    for r in report.results:
        snapshot = files.snapshots.get(r.dataset)
        session.add(
            DataQualityCheck(
                run_id=run_id,
                season=season,
                dataset=r.dataset,
                check_name=r.check,
                severity=r.severity,
                passed=r.passed,
                detail=(r.detail or None) and r.detail[:1024],
                metrics=r.metrics or None,
                snapshot_id=snapshot.id if snapshot is not None else None,
            )
        )


def load_season(
    session: Session, files: SeasonFiles, run_id: str, retry_rejected: bool = False
) -> SeasonResult:
    season = files.season
    report = ValidationReport()
    snapshots = files.snapshots

    missing = sorted(set(DATASET_BY_TAG.values()) - set(snapshots))
    if missing:
        report.add("season", "files_present", False, ERROR, f"missing files: {missing}")
        return SeasonResult(season, "rejected", report)

    # Compare with what the mirror holds rather than trusting snapshot statuses,
    # which survive the mirror being emptied (a downgrade, a manual delete).
    if mirror_lineage(session, season).get(season) == sorted(s.id for s in snapshots.values()):
        logger.info("Season %s unchanged since last load; skipping", season)
        return SeasonResult(season, "skipped_unchanged", report)

    # A version rejected before stays rejected until upstream publishes a new one,
    # unless the rejection was our bug and the run is retried explicitly.
    previously_rejected = [
        d for d, s in snapshots.items() if s.status == "rejected" and not retry_rejected
    ]
    if previously_rejected:
        report.add(
            "season",
            "not_previously_rejected",
            False,
            ERROR,
            f"same file versions were rejected before: {previously_rejected}",
        )
    else:
        _validate_and_stage(session, files, report)

    status = "loaded" if report.ok else "rejected"
    rows: dict[str, int] = {}
    if status == "loaded":
        try:
            for dataset, model in (
                ("schedule", SdvSchedule),
                ("player_box", SdvPlayerBox),
                ("shots", SdvShot),
            ):
                df = files.staged[dataset]
                _replace_season(session, model, season, df, snapshots[dataset].id)
                rows[dataset] = len(df)
            for s in snapshots.values():
                s.status = "loaded"
            session.commit()
        except Exception:
            session.rollback()
            raise
    else:
        session.rollback()
        for s in snapshots.values():
            if s.status != "loaded":
                s.status = "rejected"
        session.commit()

    _record_checks(session, run_id, season, files, report)
    session.commit()
    return SeasonResult(season, status, report, rows)


def _validate_and_stage(session: Session, files: SeasonFiles, report: ValidationReport) -> None:
    raw_schedule = read_parquet_checked(
        report, "schedule", files.paths["schedule"], RAW_SCHEDULE_COLUMNS
    )
    raw_box = read_parquet_checked(report, "player_box", files.paths["player_box"], RAW_BOX_COLUMNS)
    raw_pbp = read_parquet_checked(report, "shots", files.paths["shots"], RAW_PBP_COLUMNS)
    if raw_schedule is None or raw_box is None or raw_pbp is None:
        return

    schedule = transform_schedule(raw_schedule)
    official = set(schedule["game_id"])
    excluded = sorted(set(raw_box["game_id"].unique()) - official)
    report.add(
        "player_box",
        "excluded_unofficial_games",
        True,
        WARNING,
        f"excluded {len(excluded)} non-NBA or preseason games" if excluded else "",
        game_ids=[int(g) for g in excluded[:50]],
    )
    box, no_athlete = transform_box(raw_box, official)
    report.add(
        "player_box",
        "rows_without_player",
        no_athlete == 0,
        WARNING,
        f"dropped {no_athlete} rows with no athlete id" if no_athlete else "",
        dropped=no_athlete,
    )
    shots = transform_shots(raw_pbp, official)

    for sub in (
        validate_schedule(schedule),
        validate_player_box(box),
        validate_shots(shots, set(box["game_id"])),
    ):
        report.results.extend(sub.results)

    for dataset, model, df in (("player_box", SdvPlayerBox, box), ("shots", SdvShot, shots)):
        new_counts = df.groupby("game_id").size()
        check_no_row_loss(
            report, dataset, _existing_counts(session, model, files.season), new_counts
        )
    files.staged = {"schedule": schedule, "player_box": box, "shots": shots}


def loaded_snapshot_ids(session: Session) -> list[int]:
    """Latest loaded snapshot per file: the data versions behind the current mirror."""
    latest = (
        select(func.max(SourceSnapshot.id))
        .where(SourceSnapshot.status == "loaded")
        .group_by(SourceSnapshot.asset_name)
    )
    return sorted(session.scalars(latest).all())


def _manifest_files(raw_dir: Path) -> list[DownloadedFile]:
    entries = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    files = []
    for e in entries:
        updated = e.get("upstream_updated_at")
        asset = ReleaseAsset(
            tag=e["tag"],
            name=e["name"],
            season=e["season"],
            size=e["size"],
            expected_sha256=e.get("expected_sha256"),
            updated_at=pd.Timestamp(updated).to_pydatetime() if updated else None,
            url=e["url"],
        )
        files.append(
            DownloadedFile(asset, raw_dir / e["path"], e["sha256"], e["size"], e["digest_verified"])
        )
    return files


def group_by_season(
    files: list[DownloadedFile], snapshots: list[SourceSnapshot]
) -> list[SeasonFiles]:
    seasons: dict[int, SeasonFiles] = {}
    for f, snapshot in zip(files, snapshots, strict=True):
        dataset = DATASET_BY_TAG[f.asset.tag]
        group = seasons.setdefault(f.asset.season, SeasonFiles(f.asset.season))
        group.snapshots[dataset] = snapshot
        group.paths[dataset] = f.path
    return [seasons[s] for s in sorted(seasons)]


def latest_raw_dir(root: Path) -> Path:
    candidates = sorted(p for p in root.iterdir() if (p / "manifest.json").is_file())
    if not candidates:
        raise FileNotFoundError(f"No downloads with a manifest.json under {root}")
    return candidates[-1]


def load_from_raw_dir(
    session: Session, raw_dir: Path, run_id: str, retry_rejected: bool = False
) -> list[SeasonResult]:
    files = _manifest_files(raw_dir)
    snapshots = record_snapshots(session, files, current_season=max(f.asset.season for f in files))
    return [
        load_season(session, group, run_id, retry_rejected)
        for group in group_by_season(files, snapshots)
    ]


def _annotate(level: str, message: str) -> None:
    (logger.error if level == "error" else logger.warning)(message)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level}::{message}")


def report_load(
    session: Session, results: list[SeasonResult], run_id: str, raw_dir: Path
) -> list[int]:
    """Log and annotate each season's checks, record the run, return rejected seasons."""
    for result in results:
        for w in result.report.warnings:
            _annotate("warning", f"{result.season} {w.dataset}.{w.check}: {w.detail}")
        for f in result.report.failures:
            _annotate("error", f"{result.season} {f.dataset}.{f.check}: {f.detail}")
        logger.info("Season %s: %s %s", result.season, result.status, result.rows)

    rejected = [r.season for r in results if r.status == "rejected"]
    update_pipeline_metadata(
        session,
        pipeline_name="sdv_load",
        status="rejected" if rejected else "completed",
        details={
            "run_id": run_id,
            "raw_dir": str(raw_dir),
            "seasons": {r.season: {"status": r.status, "rows": r.rows} for r in results},
        },
        success=not rejected,
    )
    if rejected:
        _annotate("error", f"Rejected seasons {rejected}; the mirror keeps the last good data")
    return rejected


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Validate and load sportsdataverse files")
    parser.add_argument("--raw-dir", type=Path, default=None, help="Download dir with manifest")
    parser.add_argument(
        "--retry-rejected",
        action="store_true",
        help="Re-validate file versions that an earlier run rejected",
    )
    parser.add_argument(
        "--resync",
        action="store_true",
        help="Rebuild players, games, stats and shots from the mirror even if unchanged",
    )
    args = parser.parse_args()

    from chiron.db.session import get_session_factory

    settings = get_settings()
    raw_dir = args.raw_dir or latest_raw_dir(Path(settings.raw_data_dir))
    run_id = os.environ.get("GITHUB_RUN_ID") or uuid.uuid4().hex
    session = get_session_factory()()
    try:
        results = load_from_raw_dir(session, raw_dir, run_id, args.retry_rejected)
        rejected = report_load(session, results, run_id, raw_dir)
        # Rejected seasons keep their old mirror rows, so syncing them is a no-op.
        sync_domain(session, force=args.resync)
    finally:
        session.close()

    if rejected:
        sys.exit(1)


if __name__ == "__main__":
    main()
