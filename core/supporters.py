"""«Нас поддерживают»: список тех, кто поддержал проект, для Web UI.

Список лежит в supporters.json в репозитории: донаты DonationAlerts туда переносит
tools/sync_supporters.py — со страницы виджета, сохранённой из браузера (--from-widget),
или в GitHub Actions по ключу; остальное автор дописывает руками. Программа
берёт свежую версию с GitHub (не чаще раза в 15 минут, ждёт не дольше нескольких
секунд), а без интернета показывает копию, которая пришла вместе с программой.

Виджет DonationAlerts встроить нельзя: он запрещает показ внутри других страниц
(X-Frame-Options: SAMEORIGIN) и без секретного ключа виджета пустой, а ключ в открытом
коде стал бы общим. Поэтому ключ живёт только в секретах GitHub, а здесь нет ни ключей,
ни запросов к DonationAlerts.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from datetime import date, timedelta
from pathlib import Path

import requests
import urllib3

PROJECT = Path(__file__).resolve().parent.parent
LOCAL_FILE = PROJECT / "supporters.json"
REMOTE_URL = "https://raw.githubusercontent.com/PXSYS13/yadisk_backup/main/supporters.json"
# Свежий список берём раз в 15 минут; если GitHub не ответил — пробуем снова через 5 минут
CACHE_SEC = 900
RETRY_SEC = 300
FORCE_COOLDOWN_SEC = 30
FETCH_TIMEOUT = (3, 5)
MAX_BYTES = 256 * 1024
MAX_ITEMS = 500
MAX_NAME = 40
MAX_MESSAGE = 160
ANONYMOUS = "Аноним"
# «Больше всех помогли»: все донаты человека вместе от этой суммы (supporters.json → top_min_rub)
TOP_MIN_RUB = 500
TOP_LIMIT = 10
# Только чтобы расставить людей по местам: суммы в разных валютах сравниваются в рублях по
# округлённому курсу. На экране каждая сумма остаётся в своей валюте
RUB_RATE = {"RUB": 1, "USD": 90, "EUR": 100, "KZT": 0.18, "UAH": 2.2, "BYN": 28}

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")

_lock = threading.Lock()
_cache: dict | None = None  # {"fetched_at": monotonic, "until": monotonic, "result": {...}}


def _clean_text(value, limit: int) -> str:
    """Одна строка без лишних пробелов и невидимых знаков, не длиннее limit (обрезанное — с многоточием).

    Невидимые знаки (нулевой ширины, разворот текста справа налево) прятали бы ссылку от фильтра
    и меняли бы порядок букв на экране.
    """
    if not isinstance(value, str):
        return ""
    value = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in unicodedata.normalize("NFKC", value)
                    if unicodedata.category(ch) not in ("Cf", "Co", "Cs", "Cn"))
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _clean_date(value) -> str | None:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def _clean_amount(value) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 10 ** 9:
        return None
    value = round(float(value), 2)
    return int(value) if value.is_integer() else value


def normalize(raw) -> dict:
    """Проверенный список {"updated", "supporters"}: мусор отброшен, новые сверху.

    Порог «Больше всех помогли» (top_min_rub) попадает в ответ, только если он задан числом.
    Файл правит человек руками, поэтому ошибка в одной записи не должна прятать остальные.
    """
    items = raw.get("supporters") if isinstance(raw, dict) else None
    out: list[dict] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        currency = item.get("currency")
        out.append({
            "name": _clean_text(item.get("name"), MAX_NAME) or ANONYMOUS,
            "amount": _clean_amount(item.get("amount")),
            "currency": currency if isinstance(currency, str) and _CURRENCY_RE.fullmatch(currency) else "RUB",
            "date": _clean_date(item.get("date")),
            "message": _clean_text(item.get("message"), MAX_MESSAGE) or None,
        })
    # Сортировка устойчивая: записи одного дня остаются в порядке файла. Обрезаем после неё:
    # донаты в файле идут первыми, и при 500+ донатах обрезка до сортировки теряла записи вручную
    out.sort(key=lambda x: x["date"] or "", reverse=True)
    result = {"updated": _clean_date(raw.get("updated")) if isinstance(raw, dict) else None,
              "supporters": out[:MAX_ITEMS]}
    top_min = raw.get("top_min_rub") if isinstance(raw, dict) else None
    if isinstance(top_min, int) and not isinstance(top_min, bool) and 0 <= top_min < 10 ** 9:
        result["top_min_rub"] = top_min
    ny_goal = raw.get("ny_goal_rub") if isinstance(raw, dict) else None
    if isinstance(ny_goal, int) and not isinstance(ny_goal, bool) and 0 <= ny_goal < 10 ** 9:
        result["ny_goal_rub"] = ny_goal
    return result


def active_season_year(today: date | None = None) -> int | None:
    """Год начала новогоднего сезона (1 декабря — 14 января), иначе None."""
    today = today or date.today()
    if today.month == 12:
        return today.year
    if today.month == 1 and today.day <= 14:
        return today.year - 1
    return None


def season_summary(items: list[dict], season_year: int, goal_rub: int | None = None) -> dict:
    """Итоги новогоднего сезона (1 декабря season_year — 14 января season_year + 1)."""
    start = f"{season_year}-12-01"
    end = f"{season_year + 1}-01-14"
    season_items = [x for x in items if x.get("date") and start <= x["date"] <= end]
    return {
        "key": f"ny-{season_year}",
        "year": season_year,
        "donations": len(season_items),
        "people": count_people(season_items),
        "wishes": sum(1 for x in season_items if x.get("message")),
        "rub": round(sum((x["amount"] or 0) * RUB_RATE.get(x["currency"], 0) for x in season_items)),
        "goal_rub": goal_rub if isinstance(goal_rub, int) and not isinstance(goal_rub, bool) and goal_rub > 0 else None,
    }


def count_people(items: list[dict]) -> int:
    """Сколько людей: повторные донаты под одним именем — один человек, анонимы — каждый свой."""
    names = set()
    anonymous = 0
    for item in items:
        if item["name"] == ANONYMOUS:
            anonymous += 1
        else:
            names.add(item["name"].casefold())
    return len(names) + anonymous


def top_supporters(items: list[dict], min_rub: int | None = None, limit: int = TOP_LIMIT) -> list[dict]:
    """«Больше всех помогли»: люди, которые поддержали проект в сумме от min_rub рублей.

    Донаты под одним именем складываются, как в count_people. «Аноним» каждый раз другой
    человек и просил имя не показывать, поэтому в топ не попадает. Места — по сумме в рублях,
    при равной сумме выше тот, кто поддержал раньше. sums — суммы в своих валютах, крупная первой.
    """
    min_rub = TOP_MIN_RUB if min_rub is None else min_rub
    people: dict[str, dict] = {}
    for i, item in enumerate(items):
        if item["name"] == ANONYMOUS or item["amount"] is None:
            continue
        # Список отсортирован от новых к старым: имя остаётся таким, как человек подписался в последний раз
        p = people.setdefault(item["name"].casefold(),
                              {"name": item["name"], "sums": {}, "donations": 0, "since": None, "rub": 0.0})
        p["sums"][item["currency"]] = p["sums"].get(item["currency"], 0) + item["amount"]
        p["donations"] += 1
        p["rub"] += item["amount"] * RUB_RATE.get(item["currency"], 0)
        # Дата без времени: внутри дня раньше тот, кто ниже в списке
        p["oldest"] = i
        if item["date"] and (p["since"] is None or item["date"] < p["since"]):
            p["since"] = item["date"]
    ranked = sorted((p for p in people.values() if p["rub"] > 0 and p["rub"] >= min_rub),
                    key=lambda p: (-p["rub"], p["since"] or "9999-12-31", -p["oldest"]))
    return [{
        "name": p["name"],
        "donations": p["donations"],
        "since": p["since"],
        "sums": [{"amount": _clean_amount(amount), "currency": currency} for currency, amount
                 in sorted(p["sums"].items(), key=lambda kv: -kv[1] * RUB_RATE.get(kv[0], 0))],
    } for p in ranked[:limit]]


def load_local(path: Path | None = None) -> dict | None:
    """Копия списка, пришедшая вместе с программой (None — файла нет или он испорчен)."""
    try:
        with open(path or LOCAL_FILE, encoding="utf-8") as f:
            return normalize(json.load(f))
    except (OSError, ValueError):
        return None


def fetch_remote(url: str | None = None) -> dict | None:
    """Свежий список с GitHub или None (нет сети, ответ не 200, слишком большой, не JSON)."""
    url = REMOTE_URL if url is None else url
    if not url:
        return None
    try:
        with requests.get(url, timeout=FETCH_TIMEOUT, stream=True,
                          headers={"Accept": "application/json"}) as r:
            if r.status_code != 200:
                return None
            body = r.raw.read(MAX_BYTES + 1, decode_content=True)
        if len(body) > MAX_BYTES:
            return None
        raw = json.loads(body.decode("utf-8"))
        # «[]», «null» или ошибка вместо списка — не повод заменить хороший список пустым
        if not isinstance(raw, dict) or not isinstance(raw.get("supporters"), list):
            return None
        return normalize(raw)
    # r.raw.read бросает ошибки urllib3 (замолчал посреди ответа, оборвал связь), а не requests
    except (requests.RequestException, urllib3.exceptions.HTTPError, OSError, ValueError):
        return None


def get_supporters(now: float | None = None, *, force: bool = False) -> dict:
    """Список для «Нас поддерживают»: с GitHub, иначе последний полученный, иначе копия из программы.

    source: github | local — откуда список. stale — GitHub на последний запрос не ответил, список
    прежний; received_at — когда он получен с GitHub (None — копия из программы).
    force=True позволяет обновить с GitHub вручную (не чаще раза в FORCE_COOLDOWN_SEC).
    """
    global _cache
    now = time.monotonic() if now is None else now
    with _lock:
        if _cache and (
            (not force and now < _cache["until"])
            or (force and now - _cache.get("fetched_at", 0.0) < FORCE_COOLDOWN_SEC)
        ):
            return _cache["result"]
        stale = _cache["result"] if _cache and _cache["result"]["source"] == "github" else None
    remote = fetch_remote()
    if remote is not None:
        result = {**remote, "source": "github", "stale": False, "received_at": int(time.time())}
        until = now + CACHE_SEC
    elif stale is not None:
        result, until = {**stale, "stale": True}, now + RETRY_SEC
    else:
        local = load_local() or {"updated": None, "supporters": []}
        result, until = {**local, "source": "local", "stale": True, "received_at": None}, now + RETRY_SEC
    with _lock:
        _cache = {"fetched_at": now, "until": until, "result": result}
    return result


# Демо для проверки экранов без сети (YADISK_DEMO=1): имена придуманы
_DEMO = (
    ("Анна П.", 500, 0, "Спасибо, вернула все фото мамы!"), ("Сергей", 300, 1, None),
    ("Мария К.", 1000, 2, "Лучшая программа"), ("Дмитрий", 200, 3, None),
    ("Елена В.", 750, 4, "Спасли архив свадьбы"), ("Игорь", 150, 7, None), ("Ольга", 500, 8, None),
    ("Алексей Н.", 2000, 10, "Так держать"), ("Наталья", 250, 14, None), ("Павел", 100, 15, None),
    ("Татьяна С.", 400, 21, "Спасибо за труд"), ("Аноним", 300, 30, None),
)


_DEMO_FESTIVE_MESSAGES = (
    "С наступающим! Спасибо, что вернули все фото мамы!",
    "С Новым годом! Пусть проект развивается и дальше",
    "Лучшая программа, удачи и тепла в новом году!",
)


def demo(today: date | None = None) -> dict:
    today = today or date.today()
    in_season = active_season_year(today) is not None
    items = []
    for i, (n, a, d, m) in enumerate(_DEMO):
        msg = _DEMO_FESTIVE_MESSAGES[i] if in_season and i < len(_DEMO_FESTIVE_MESSAGES) else m
        items.append({"name": n, "amount": a, "currency": "RUB", "date": (today - timedelta(days=d)).isoformat(),
                      "message": msg})
    return {
        "updated": today.isoformat(),
        "source": "demo",
        "ny_goal_rub": 20000,
        "supporters": items,
    }
