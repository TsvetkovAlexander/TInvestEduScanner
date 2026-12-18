"""Общее для всех скриптов: настройки из .env, клиент API, справочник инструментов.

Справочник (все акции и фьючерсы) скачивается редко и хранится в data/reference.json:
запросы shares()/futures() у брокера ограничены (15 в минуту).
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from t_tech.invest import AsyncClient
from t_tech.invest.constants import INVEST_GRPC_API
from t_tech.invest.utils import money_to_decimal, quotation_to_decimal

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
load_dotenv(ROOT / ".env")

MSK = timezone(timedelta(hours=3))
TOKEN = os.getenv("TINVEST_TOKEN", "").strip()
SHARE_COMMISSION_PCT = float(os.getenv("SHARE_COMMISSION_PCT", 0.04))
FUTURE_COMMISSION_PCT = float(os.getenv("FUTURE_COMMISSION_PCT", 0.015))
SCAN_SEC = float(os.getenv("SCAN_SEC", 60))

REFERENCE_FILE = DATA_DIR / "reference.json"
REFERENCE_TTL_H = 12
REFERENCE_VERSION = 3      # меняется вместе с полями справочника: старый кэш скачается заново
MIN_GAP_SEC = 0.5          # не чаще 2 запросов в секунду


def setup_console() -> None:
    sys.stdout.reconfigure(encoding="utf-8")   # консоль Windows — cp1251


def client(token: str = "") -> AsyncClient:
    if not (token or TOKEN):
        sys.exit("Не задан TINVEST_TOKEN в .env")
    return AsyncClient(token or TOKEN, target=INVEST_GRPC_API, app_name="TInvestEduScanner")


_last_call = 0.0


async def slow(coro_fn):
    """Вызов API не чаще раза в MIN_GAP_SEC."""
    global _last_call
    wait = _last_call + MIN_GAP_SEC - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    _last_call = time.monotonic()
    return await coro_fn()


def q(x) -> float:
    return float(quotation_to_decimal(x))


def money(x) -> float:
    return float(money_to_decimal(x))


async def reference(c: AsyncClient) -> dict:
    """Акции TQBR и фьючерсы на них (как есть, без фильтров по торгам)."""
    if REFERENCE_FILE.exists():
        saved = json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))
        if (saved.get("version") == REFERENCE_VERSION
                and time.time() - saved["saved_at"] < REFERENCE_TTL_H * 3600):
            return saved
    shares = {s.position_uid: {"ticker": s.ticker, "uid": s.uid, "lot": s.lot,
                               "short": s.short_enabled_flag}
              for s in (await slow(c.instruments.shares)).instruments
              if s.class_code == "TQBR"}
    futures = []
    for f in (await slow(c.instruments.futures)).instruments:
        if f.basic_asset_position_uid not in shares:
            continue
        step = q(f.min_price_increment)
        futures.append({
            "share": shares[f.basic_asset_position_uid]["ticker"],
            "share_uid": shares[f.basic_asset_position_uid]["uid"],
            "share_short": shares[f.basic_asset_position_uid]["short"],
            "ticker": f.ticker, "uid": f.uid,
            "expiration": f.expiration_date.isoformat(),
            "size": q(f.basic_asset_size),
            "rub_per_price": q(f.min_price_increment_amount) / step if step else 0.0,
            "margin_buy": money(f.initial_margin_on_buy),     # ГО на 1 контракт
            "margin_sell": money(f.initial_margin_on_sell),
        })
    data = {"version": REFERENCE_VERSION, "saved_at": time.time(), "shares": shares, "futures": futures}
    DATA_DIR.mkdir(exist_ok=True)
    REFERENCE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


async def last_prices(c: AsyncClient, uids: list[str]) -> dict[str, float]:
    resp = await slow(lambda: c.market_data.get_last_prices(instrument_id=uids))
    return {x.instrument_uid: q(x.price) for x in resp.last_prices if q(x.price) > 0}


def days_left(expiration: str) -> float:
    return (datetime.fromisoformat(expiration) - datetime.now(timezone.utc)).total_seconds() / 86400


def run_forever(pass_fn, once: bool) -> None:
    """Один проход или бесконечный цикл с паузой SCAN_SEC."""
    async def main():
        async with client() as c:
            while True:
                try:
                    await pass_fn(c)
                except Exception as exc:
                    print(f"Ошибка прохода: {exc!r}")
                if once:
                    return
                await asyncio.sleep(SCAN_SEC)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nОстановлено.")
