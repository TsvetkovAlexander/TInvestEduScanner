"""Дивиденды: история в data/dividends.json и проверка отсечек до экспирации.

Если в окне «сегодня — экспирация» есть известная отсечка или в те же даты прошлых
лет (± MARGIN_DAYS) были отсечки, разница цен акции и фьючерса — это ожидаемый
дивиденд, а не арбитраж.

Записи только дописываются: если API перестанет отдавать старую выплату, она останется
в файле. Обновление — раз в сутки по бумаге и только для бумаг, которые показывает сканер.
"""
import json
import time
from datetime import date, datetime, timedelta, timezone

from common import DATA_DIR, MSK, money, slow

FILE = DATA_DIR / "dividends.json"
HISTORY_YEARS = 10       # сколько лет истории скачивать
CHECK_YEARS = 5          # сколько прошлых лет сверять
MARGIN_DAYS = 14         # запас вокруг дат прошлых отсечек
REFRESH_H = 24
FAIL_RETRY_SEC = 3600    # бумагу с ошибкой не переспрашиваем раньше

_failed: dict[str, float] = {}     # тикер → time.monotonic() ошибки


def _load() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FILE)


def _stale(entry: dict | None) -> bool:
    if not entry or not entry.get("updated"):
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(entry["updated"])
    return age > timedelta(hours=REFRESH_H)


async def refresh(c, shares: dict[str, str]) -> dict:
    """shares: тикер → uid. Скачивает только устаревшие; возвращает всю историю."""
    data = _load()
    mono = time.monotonic()
    todo = [t for t in shares if _stale(data.get(t))
            and mono - _failed.get(t, -FAIL_RETRY_SEC) >= FAIL_RETRY_SEC]
    now = datetime.now(timezone.utc)
    for i, ticker in enumerate(todo):
        uid = shares[ticker]
        try:
            resp = await slow(lambda: c.instruments.get_dividends(
                instrument_id=uid, from_=now - timedelta(days=365 * HISTORY_YEARS),
                to=now + timedelta(days=365)))
        except Exception as exc:
            print(f"Дивиденды {ticker} не получены: {exc!r}")
            if "RESOURCE_EXHAUSTED" in repr(exc):     # лимит — остальные тоже подождут
                for t in todo[i:]:
                    _failed[t] = time.monotonic()
                break
            _failed[ticker] = time.monotonic()
            continue
        _failed.pop(ticker, None)
        entry = data.setdefault(ticker, {"dividends": []})
        known = {d["cut_date"] for d in entry["dividends"]}
        for d in resp.dividends:
            cut = d.last_buy_date if d.last_buy_date.year > 1970 else d.record_date
            if cut.year <= 1970 or cut.date().isoformat() in known:
                continue
            known.add(cut.date().isoformat())
            entry["dividends"].append({"cut_date": cut.date().isoformat(),
                                       "amount": money(d.dividend_net)})
        entry["dividends"].sort(key=lambda x: x["cut_date"])
        entry["updated"] = now.isoformat()
    if todo:
        _save(data)
    return data


def _shift_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 29 февраля
        return d.replace(year=d.year - years, day=28)


def conflict(records: list[dict], start: date, end: date) -> str | None:
    """Почему в окне [start, end] арбитража нет, или None.

    1) уже известная отсечка внутри окна;
    2) в те же даты прошлых лет (± MARGIN_DAYS) были отсечки — вероятно, будут и сейчас."""
    divs = [(date.fromisoformat(d["cut_date"]), d.get("amount", 0.0)) for d in records]
    for cut, amount in divs:
        if start <= cut <= end:
            return f"отсечка {cut:%d.%m.%Y}" + (f" ({amount:g} ₽)" if amount else "")
    pad = timedelta(days=MARGIN_DAYS)
    for y in range(1, CHECK_YEARS + 1):
        lo, hi = _shift_years(start, y) - pad, _shift_years(end, y) + pad
        for cut, _ in divs:
            if lo <= cut <= hi:
                return f"в эти даты была отсечка {cut:%d.%m.%Y}"
    return None


def reason(data: dict, ticker: str, expiration: str) -> str | None:
    """Дивидендная причина для пары: окно — от сегодня (МСК) до экспирации фьючерса."""
    today = datetime.now(MSK).date()
    end = datetime.fromisoformat(expiration).astimezone(MSK).date()
    return conflict(data.get(ticker, {}).get("dividends", []), today, end)
