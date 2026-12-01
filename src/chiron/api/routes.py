from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from chiron.analysis.recommend import CALIBER, LIMIT, MAX_LIMIT
from chiron.analysis.roster import MAX_PLAYERS, NoProjections, load_projections, summarize_roster
from chiron.analysis.valuation import LeagueSettings
from chiron.categories import CATEGORIES, PERCENTAGES, PROJECTED_STATS
from chiron.db.models import PipelineMetadata, Player, PlayerProjection, ProjectionRun
from chiron.db.session import get_db

router = APIRouter()


@router.get("/players")
def list_players(db: Session = Depends(get_db)):
    players = db.scalars(select(Player).order_by(Player.full_name)).all()
    return [
        {
            "id": p.id,
            "full_name": p.full_name,
            "team_abbrev": p.team_abbrev,
            "position": p.position,
        }
        for p in players
    ]


@router.get("/pipeline/status")
def pipeline_status(db: Session = Depends(get_db)):
    rows = db.scalars(select(PipelineMetadata).order_by(PipelineMetadata.pipeline_name)).all()
    return [
        {
            "pipeline_name": row.pipeline_name,
            "last_status": row.last_status,
            "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
            "details": row.details,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in rows
    ]


def _current_run(db: Session) -> ProjectionRun:
    run = db.scalar(select(ProjectionRun).where(ProjectionRun.is_current))
    if run is None:
        raise HTTPException(status_code=404, detail="No projections yet; run chiron-project")
    return run


def _run_summary(run: ProjectionRun) -> dict:
    return {
        "id": run.id,
        "as_of_date": run.as_of_date.isoformat(),
        "season": run.season,
        "model_version": run.model_version,
        "horizon_games": run.horizon_games,
        "methods": run.methods,
    }


def _ratio(made: float, attempted: float) -> float | None:
    return round(made / attempted, 4) if attempted else None


@router.get("/projections/run")
def projection_run(db: Session = Depends(get_db)):
    """The current projection run, including how each stat backtested."""
    run = _current_run(db)
    return {**_run_summary(run), "backtest": run.backtest}


@router.get("/projections")
def list_projections(
    player_id: int | None = None,
    include_inputs: bool = False,
    db: Session = Depends(get_db),
):
    """Projected per-game stats over each player's next games, from the current run."""
    run = _current_run(db)
    stmt = (
        select(PlayerProjection, Player)
        .join(Player, Player.id == PlayerProjection.player_id)
        .where(PlayerProjection.projection_run_id == run.id)
        .order_by(PlayerProjection.points.desc())
    )
    if player_id is not None:
        stmt = stmt.where(PlayerProjection.player_id == player_id)
    players = []
    for projection, player in db.execute(stmt).all():
        stats = {s: round(getattr(projection, s), 3) for s in PROJECTED_STATS}
        for category, (made, attempted) in PERCENTAGES.items():
            stats[category] = _ratio(getattr(projection, made), getattr(projection, attempted))
        row = {
            "player_id": player.id,
            "full_name": player.full_name,
            "team_abbrev": player.team_abbrev,
            "position": player.position,
            "games_season": projection.games_season,
            "games_prev_season": projection.games_prev_season,
            "last_game_date": projection.last_game_date.isoformat(),
            "per_game": stats,
        }
        if include_inputs:
            row["inputs"] = projection.inputs
        players.append(row)
    return {"run": _run_summary(run), "players": players}


class RosterRequest(BaseModel):
    roster: list[int] = Field(min_length=1, max_length=MAX_PLAYERS, description="Player ids")
    candidates: list[int] = Field(default_factory=list, max_length=MAX_PLAYERS)
    teams: int = Field(default=12, ge=2, le=30)
    roster_size: int = Field(default=13, ge=1, le=MAX_PLAYERS)
    punts: list[Literal[CATEGORIES]] = Field(
        default_factory=list, description="Categories you punt; left out of recommendations"
    )
    limit: int = Field(default=LIMIT, ge=1, le=MAX_LIMIT, description="Recommendations to return")
    source: Literal["all", "candidates"] = Field(
        default="all", description="Recommend from all recent players, or only the candidates"
    )
    caliber: float | None = Field(
        default=CALIBER,
        gt=0,
        le=20,
        description="Largest gap in overall value between a non-candidate added and the player "
        "given up; null for no limit",
    )


@router.post("/analysis/roster")
def analyze_roster(body: RosterRequest, db: Session = Depends(get_db)):
    """Category summary for a roster, plus add/drop recommendations that add strong categories."""
    try:
        projections, run = load_projections(db)
    except NoProjections as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    settings = LeagueSettings(teams=body.teams, roster_size=body.roster_size)
    summary = summarize_roster(
        projections,
        run,
        body.roster,
        body.candidates,
        settings,
        punts=list(body.punts),
        limit=body.limit,
        source=body.source,
        caliber=body.caliber,
    )
    return summary.to_dict()
