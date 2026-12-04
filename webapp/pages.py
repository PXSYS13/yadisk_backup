"""Страницы и мелкие адреса: интерфейс (/), «Поддержать» (/donate), /api/hello, /api/supporters."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

import supporters
import utils
from utils import DONATION_URL
from webapp import paths
from webapp.demo import demo_on
from webapp.ports import APP_ID

router = APIRouter()

_APP_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


@router.get("/", response_class=HTMLResponse)
def index():
    html_path = paths.TEMPLATES_DIR / "app.html"
    if not html_path.exists():
        return HTMLResponse("<h1>UI не установлен</h1>", headers={"Content-Security-Policy": _APP_CSP})
    html = html_path.read_text(encoding="utf-8")
    # ?v=версия у статики — после обновления браузер не возьмёт старый JS из кэша, а саму
    # страницу не кешируем вовсе: после «Обновить программу» она перезагружается за новой версией
    return HTMLResponse(
        html.replace("__APP_VERSION__", utils.APP_VERSION),
        headers={"Cache-Control": "no-store, no-cache", "Content-Security-Policy": _APP_CSP},
    )


@router.get("/donate")
def donate():
    """Перенаправляет на экран «Поддержать» (README даёт этот адрес людям)."""
    return RedirectResponse(url="/#/support", status_code=307)


@router.get("/api/hello")
def api_hello():
    """Кто держит порт: вторая копия программы находит по нему первую и не запускается."""
    return {"app": APP_ID, "version": utils.APP_VERSION, "folder": str(paths.PROJECT)}


@router.get("/api/supporters")
def api_supporters(demo: str | None = None, refresh: str | None = None):
    """«Нас поддерживают»: список ведёт автор в supporters.json на GitHub.

    Синхронная функция — опрос /api/status не ждёт GitHub; список кешируется.
    """
    data = supporters.demo() if demo_on(demo) else supporters.get_supporters(force=(refresh == "1"))
    top_min = data.get("top_min_rub", supporters.TOP_MIN_RUB)
    season_year = supporters.active_season_year()
    season = (supporters.season_summary(data["supporters"], season_year, data.get("ny_goal_rub"))
              if season_year is not None else None)
    return {"ok": True, **data, "people": supporters.count_people(data["supporters"]),
            "top": supporters.top_supporters(data["supporters"], top_min), "top_min_rub": top_min,
            "season": season, "donation_url": DONATION_URL}
