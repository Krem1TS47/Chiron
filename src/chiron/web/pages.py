import logging
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from chiron.analysis.recommend import CALIBER, LIMIT, MAX_LIMIT
from chiron.analysis.roster import (
    ALL,
    CANDIDATES,
    MAX_PLAYERS,
    NoProjections,
    load_projections,
    summarize_roster,
)
from chiron.analysis.valuation import LeagueSettings
from chiron.categories import CATEGORIES
from chiron.db.models import PipelineMetadata, Player, SavedRoster
from chiron.db.session import get_db

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
router = APIRouter()

# Saved rosters belong to a browser: a random id in this cookie, with no account.
OWNER_COOKIE = "chiron_owner"
OWNER_PATTERN = re.compile(r"[A-Za-z0-9_-]{20,64}")
OWNER_MAX_AGE = 365 * 24 * 3600
MAX_SAVED = 20
NAME_LENGTH = 60


def _owner(request: Request) -> str | None:
    value = request.cookies.get(OWNER_COOKIE, "")
    return value if OWNER_PATTERN.fullmatch(value) else None


def _keep_owner(response, request: Request, owner: str):
    """Set or refresh the owner cookie, so saved rosters last a year from the last save."""
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        OWNER_COOKIE, owner, max_age=OWNER_MAX_AGE, httponly=True, samesite="lax", secure=https
    )
    return response


def _saved_rosters(db: Session, owner: str | None) -> list[SavedRoster]:
    if owner is None:
        return []
    stmt = (
        select(SavedRoster)
        .where(SavedRoster.owner == owner)
        .order_by(SavedRoster.updated_at.desc(), SavedRoster.id.desc())
    )
    return list(db.scalars(stmt).all())


def _owned(db: Session, owner: str | None, saved_id) -> SavedRoster | None:
    if owner is None or saved_id is None:
        return None
    saved = db.get(SavedRoster, saved_id)
    return saved if saved is not None and saved.owner == owner else None


def _saved_url(saved: SavedRoster) -> str:
    settings = LeagueSettings(teams=saved.teams, roster_size=saved.roster_size)
    return _roster_url(saved.roster, saved.candidates, settings, saved.punts, saved=str(saved.id))


@router.get("/", response_class=HTMLResponse)
def home(request: Request, notice: str = "", db: Session = Depends(get_db)):
    player_count = 0
    pipelines: list[PipelineMetadata] = []
    saved: list[SavedRoster] = []
    try:
        player_count = db.scalar(select(func.count()).select_from(Player)) or 0
        pipelines = list(
            db.scalars(select(PipelineMetadata).order_by(PipelineMetadata.pipeline_name)).all()
        )
        saved = _saved_rosters(db, _owner(request))
    except Exception as exc:
        logger.warning("Home page DB failure: %s", exc)

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "player_count": player_count,
            "pipelines": pipelines,
            "saved": saved,
            "saved_url": _saved_url,
            "notice": notice,
        },
    )


@router.get("/manual", response_class=HTMLResponse)
def manual(request: Request):
    """What the colors and the + and − numbers on the roster page mean."""
    return templates.TemplateResponse(request, "manual.html", {})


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


# Orders for the category summaries; the first is the default.
SORTS = {
    "standard": "Standard",
    "best": "Best first",
    "worst": "Worst first",
    "label": "Strong, neutral, punt",
}
LABEL_ORDER = {"strong": 0, "neutral": 1, "punt": 2}
# How close in overall value a trade target must be to the player given up.
CALIBERS = {"0.5": "Tight (±0.5)", "1": "Equal (±1)", "2": "Loose (±2)"}
DEFAULT_CALIBER = f"{CALIBER:g}"


def _view(
    recs: int, source: str, candidates: list[int], sort: str = "", caliber: str = ""
) -> tuple[int, str, str, str, dict[str, str]]:
    """Recommendation settings and the category sort, cleaned, plus URL params for them."""
    recs = min(max(recs, 1), MAX_LIMIT)
    source = CANDIDATES if source == CANDIDATES and candidates else ALL
    sort = sort if sort in SORTS else "standard"
    caliber = caliber if caliber in CALIBERS else DEFAULT_CALIBER
    params = {
        "recs": str(recs) if recs != LIMIT else "",
        "source": "" if source == ALL else source,
        "sort": "" if sort == "standard" else sort,
        "caliber": "" if caliber == DEFAULT_CALIBER else caliber,
    }
    return recs, source, sort, caliber, params


def _sort_categories(categories: list[dict], sort: str) -> list[dict]:
    """Category summaries in the chosen order; ties keep the standard category order."""
    if sort == "best":
        return sorted(categories, key=lambda c: -c["percentile"])
    if sort == "worst":
        return sorted(categories, key=lambda c: c["percentile"])
    if sort == "label":
        return sorted(categories, key=lambda c: (LABEL_ORDER[c["label"]], -c["percentile"]))
    return categories


def _move(ids: list[int], pid: int, direction: str) -> list[int]:
    """``ids`` with ``pid`` one place up or down; unchanged at either end."""
    if pid not in ids or direction not in ("up", "down"):
        return ids
    i = ids.index(pid)
    j = i - 1 if direction == "up" else i + 1
    if not 0 <= j < len(ids):
        return ids
    ids = list(ids)
    ids[i], ids[j] = ids[j], ids[i]
    return ids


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
    move: str = "",
    swap: str = "",
    punt: list[str] = Query(default=[]),
    saved: int | None = None,
    recs: int = LIMIT,
    source: str = ALL,
    sort: str = "",
    caliber: str = "",
    error: str = "",
    notice: str = "",
    db: Session = Depends(get_db),
):
    """Enter a roster and candidates; the state lives in the URL, so it can be bookmarked.

    ``saved`` names the saved roster being edited, so it can be updated in place.
    """
    settings = _settings(teams, roster_size)
    saved_roster = _owned(db, _owner(request), saved)
    saved_param = str(saved_roster.id) if saved_roster else ""
    roster_ids, candidate_ids = _ids(roster), _ids(candidates)
    punts = [c for c in CATEGORIES if c in punt]
    try:
        projections, run = load_projections(db)
    except NoProjections:
        return templates.TemplateResponse(request, "roster.html", {"no_projections": True})

    if add_roster or add_candidate or remove is not None or swap or move:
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
        move_id, _, direction = move.partition(":")
        if move_id.isdigit():
            roster_ids = _move(roster_ids, int(move_id), direction)
            candidate_ids = _move(candidate_ids, int(move_id), direction)
        *_, view = _view(recs, source, candidate_ids, sort, caliber)
        return RedirectResponse(
            _roster_url(
                roster_ids, candidate_ids, settings, punts, saved=saved_param, error=problem, **view
            ),
            status_code=303,
        )

    recs, source, sort, caliber, view = _view(recs, source, candidate_ids, sort, caliber)
    summary = summarize_roster(
        projections,
        run,
        roster_ids,
        candidate_ids,
        settings,
        punts,
        limit=recs,
        source=source,
        caliber=float(caliber),
    )
    data = summary.to_dict()
    data["categories"] = _sort_categories(data["categories"], sort)
    labels = sorted(_player_label(row) for row in projections.itertuples())
    return templates.TemplateResponse(
        request,
        "roster.html",
        {
            "summary": data,
            "labels": labels,
            "roster_param": ",".join(map(str, roster_ids)),
            "candidates_param": ",".join(map(str, candidate_ids)),
            "settings": settings,
            "error": error,
            "categories": CATEGORIES,
            "punts": punts,
            "saved_roster": saved_roster,
            "notice": notice,
            "recs": recs,
            "max_recs": MAX_LIMIT,
            "source": source,
            "sort": sort,
            "sorts": SORTS,
            "caliber": caliber,
            "calibers": CALIBERS,
            "sort_url": lambda key: _roster_url(
                roster_ids,
                candidate_ids,
                settings,
                punts,
                saved=saved_param,
                **{**view, "sort": "" if key == "standard" else key},
            ),
            "remove_url": lambda pid: _roster_url(
                roster_ids,
                candidate_ids,
                settings,
                punts,
                saved=saved_param,
                remove=str(pid),
                **view,
            ),
            "move_url": lambda pid, direction: _roster_url(
                roster_ids,
                candidate_ids,
                settings,
                punts,
                saved=saved_param,
                move=f"{pid}:{direction}",
                **view,
            ),
            "swap_url": lambda add, drop: _roster_url(
                roster_ids,
                candidate_ids,
                settings,
                punts,
                saved=saved_param,
                swap=f"{add}:{drop}",
                **view,
            ),
        },
    )


async def _form(request: Request) -> dict[str, list[str]]:
    """A urlencoded form body, parsed without needing python-multipart."""
    return parse_qs((await request.body()).decode(), keep_blank_values=True)


def _first(form: dict[str, list[str]], key: str, default: str = "") -> str:
    return form.get(key, [default])[0]


def _int(value: str, default: int) -> int:
    return int(value) if value.strip().isdigit() else default


@router.post("/roster/save")
async def save_roster(request: Request, db: Session = Depends(get_db)):
    """Save the roster on the page, or update the saved roster it came from."""
    form = await _form(request)
    owner = _owner(request) or secrets.token_urlsafe(24)
    settings = _settings(_int(_first(form, "teams"), 12), _int(_first(form, "roster_size"), 13))
    roster_ids = _ids(_first(form, "roster"))[:MAX_PLAYERS]
    candidate_ids = [i for i in _ids(_first(form, "candidates")) if i not in roster_ids]
    candidate_ids = candidate_ids[:MAX_PLAYERS]
    punts = [c for c in CATEGORIES if c in form.get("punt", [])]
    name = " ".join(_first(form, "name").split())[:NAME_LENGTH] or "Untitled roster"
    existing = _owned(db, owner, _int(_first(form, "saved"), -1))
    update = _first(form, "action") == "update" and existing is not None

    *_, view = _view(
        _int(_first(form, "recs"), LIMIT),
        _first(form, "source"),
        candidate_ids,
        _first(form, "sort"),
        _first(form, "caliber"),
    )

    def back(**extra):
        saved = str(existing.id) if existing else ""
        url = _roster_url(roster_ids, candidate_ids, settings, punts, saved=saved, **view, **extra)
        return _keep_owner(RedirectResponse(url, status_code=303), request, owner)

    if not roster_ids:
        return back(error="Add at least one roster player before saving.")
    if not update and len(_saved_rosters(db, owner)) >= MAX_SAVED:
        return back(error=f"You can save up to {MAX_SAVED} rosters; delete one on the home page.")

    target = existing if update else SavedRoster(owner=owner)
    target.name = name
    target.roster = roster_ids
    target.candidates = candidate_ids
    target.teams = settings.teams
    target.roster_size = settings.roster_size
    target.punts = punts
    db.add(target)
    db.commit()
    existing = target
    return back(notice=f"Saved “{name}”.")


@router.post("/roster/saved/{saved_id}/delete")
def delete_roster(saved_id: int, request: Request, db: Session = Depends(get_db)):
    saved = _owned(db, _owner(request), saved_id)
    notice = ""
    if saved is not None:
        notice = f"Deleted “{saved.name}”."
        db.delete(saved)
        db.commit()
    url = "/?" + urlencode({"notice": notice}) if notice else "/"
    return RedirectResponse(url, status_code=303)
