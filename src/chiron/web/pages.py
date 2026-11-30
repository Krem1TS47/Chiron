import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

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
