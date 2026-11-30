import logging
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from chiron.analysis.roster import MAX_PLAYERS, NoProjections, load_projections, summarize_roster
from chiron.analysis.valuation import LeagueSettings
from chiron.categories import CATEGORIES
from chiron.db.models import PipelineMetadata, Player
from chiron.db.session import get_db

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    player_count = 0
    pipelines: list[PipelineMetadata] = []
    try:
        player_count = db.scalar(select(func.count()).select_from(Player)) or 0
        pipelines = list(
            db.scalars(select(PipelineMetadata).order_by(PipelineMetadata.pipeline_name)).all()
        )
    except Exception as exc:
        logger.warning("Home page DB failure: %s", exc)

    return templates.TemplateResponse(
        request,
        "index.html",
        {"player_count": player_count, "pipelines": pipelines},
    )


def _ids(value: str | None) -> list[int]:
    ids = []
    for part in (value or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return list(dict.fromkeys(ids))


def _roster_url(
    roster: list[int],
    candidates: list[int],
    settings: LeagueSettings,
    punts: list[str] = (),
    **extra,
) -> str:
    params = [
        ("roster", ",".join(map(str, roster))),
        ("candidates", ",".join(map(str, candidates))),
        ("teams", settings.teams),
        ("roster_size", settings.roster_size),
        *(("punt", c) for c in punts),
        *((k, v) for k, v in extra.items() if v),
    ]
    return "/roster?" + urlencode([(k, v) for k, v in params if v != ""])


def _player_label(row) -> str:
    return f"{row.full_name} ({row.team_abbrev})" if row.team_abbrev else row.full_name


def _resolve(text: str, projections) -> int | None:
    """A typed or picked player, by datalist label or by unique name."""
    text = (text or "").strip()
    if not text:
        return None
    for row in projections.itertuples():
        if _player_label(row) == text:
            return int(row.Index)
    matches = projections.index[projections["full_name"].str.lower() == text.lower()]
    return int(matches[0]) if len(matches) == 1 else None


def _settings(teams: int, roster_size: int) -> LeagueSettings:
    return LeagueSettings(
        teams=min(max(teams, 2), 30), roster_size=min(max(roster_size, 1), MAX_PLAYERS)
    )


@router.get("/roster", response_class=HTMLResponse)
def roster_page(
    request: Request,
    roster: str = "",
    candidates: str = "",
    teams: int = 12,
    roster_size: int = 13,
    add_roster: str = "",
    add_candidate: str = "",
    remove: int | None = None,
    swap: str = "",
    punt: list[str] = Query(default=[]),
    error: str = "",
    db: Session = Depends(get_db),
):
    """Enter a roster and candidates; the state lives in the URL, so it can be bookmarked."""
    settings = _settings(teams, roster_size)
    roster_ids, candidate_ids = _ids(roster), _ids(candidates)
    punts = [c for c in CATEGORIES if c in punt]
    try:
        projections, run = load_projections(db)
    except NoProjections:
        return templates.TemplateResponse(request, "roster.html", {"no_projections": True})

    if add_roster or add_candidate or remove is not None or swap:
        problem = ""
        add_id, _, drop_id = swap.partition(":")
        if add_id.isdigit() and drop_id.isdigit() and int(drop_id) in roster_ids:
            # Make a recommended move: the candidate takes the dropped player's place.
            roster_ids = [int(add_id) if i == int(drop_id) else i for i in roster_ids]
            candidate_ids = [i for i in candidate_ids if i != int(add_id)]
        for text, target, other in (
            (add_roster, roster_ids, candidate_ids),
            (add_candidate, candidate_ids, roster_ids),
        ):
            if not text:
                continue
            pid = _resolve(text, projections)
            if pid is None:
                problem = f"No projected player matches “{text}”."
            elif len(target) >= MAX_PLAYERS:
                problem = f"At most {MAX_PLAYERS} players per list."
            else:
                if pid in other:
                    other.remove(pid)
                if pid not in target:
                    target.append(pid)
        if remove is not None:
            roster_ids = [i for i in roster_ids if i != remove]
            candidate_ids = [i for i in candidate_ids if i != remove]
        return RedirectResponse(
            _roster_url(roster_ids, candidate_ids, settings, punts, error=problem),
            status_code=303,
        )

    summary = summarize_roster(projections, run, roster_ids, candidate_ids, settings, punts)
    labels = sorted(_player_label(row) for row in projections.itertuples())
    return templates.TemplateResponse(
        request,
        "roster.html",
        {
            "summary": summary.to_dict(),
            "labels": labels,
            "roster_param": ",".join(map(str, roster_ids)),
            "candidates_param": ",".join(map(str, candidate_ids)),
            "settings": settings,
            "error": error,
            "categories": CATEGORIES,
            "punts": punts,
            "remove_url": lambda pid: _roster_url(
                roster_ids, candidate_ids, settings, punts, remove=str(pid)
            ),
            "swap_url": lambda add, drop: _roster_url(
                roster_ids, candidate_ids, settings, punts, swap=f"{add}:{drop}"
            ),
        },
    )
