"""Арбитраж акция ↔ ближайший квартальный фьючерс на неё.

python basis_scan.py        — проход раз в SCAN_SEC секунд
python basis_scan.py once   — один проход


Контанго (фьючерс дороже): купить акции, продать фьючерс.
Бэквордация (фьючерс дешевле): шорт акций, купить фьючерс — только если брокер даёт
шортить акцию (short_enabled_flag); за перенос шорта платим BASIS_SHORT_FEE_PCT_YEAR.
Доходность = (разница цен − комиссии − проскальзывание − плата за шорт)
/ (акции или обеспечение шорта + ГО) × 365 / дней до экспирации.
ГО — биржевое по направлению фьючерса: при контанго — на продажу, при бэквордации — на покупку.
Проскальзывание — BASIS_SLIPPAGE_PCT от объёма обеих ног на выходе.

Проход:
1. Последние цены всех пар одним запросом — грубая оценка.
2. Пары с оценкой ≥ порог − PREFILTER_PCT_YEAR (не больше MAX_BOOKS): статус торгов и
   лучшие цены стакана — покупаем по аску, продаём по биду. Глубина стакана НЕ проверяется:
   лучший уровень может держать всего пару лотов.
3. Дивиденды: отсечка до экспирации или в те же даты прошлых лет — пометка ДИВ
   (разница цен там — ожидаемый дивиденд, а не арбитраж).

Метки: >>> — выше порога по стакану и без дивидендов; ДИВ — отсечка в окне;
≈ перед доходностью — по последней цене (торгов нет, стакан пуст или пара далеко от порога).
"""
import os
import sys
from datetime import datetime

from t_tech.invest import SecurityTradingStatus

import dividends
from common import (FUTURE_COMMISSION_PCT, MSK, SHARE_COMMISSION_PCT, days_left, last_prices, q,
                    reference, run_forever, setup_console, slow)

THRESHOLD = float(os.getenv("BASIS_THRESHOLD_PCT_YEAR", 15))
SHORT_FEE_PCT_YEAR = float(os.getenv("BASIS_SHORT_FEE_PCT_YEAR", 20))   # плата за перенос шорта
SHORT_MARGIN_PCT = float(os.getenv("BASIS_SHORT_MARGIN_PCT", 100))      # свои деньги под шорт, % суммы
SLIPPAGE_PCT = float(os.getenv("BASIS_SLIPPAGE_PCT", 0.05))             # на выходе, % от обеих ног
MIN_DAYS = 3
TOP = 15
PREFILTER_PCT_YEAR = 5   # стаканы смотрим, если грубая оценка ≥ порог − столько
MAX_BOOKS = 15           # пар со стаканами за проход (2 стакана на пару)
STATUS_CHUNK = 200       # инструментов в одном GetTradingStatuses


def nearest_futures(ref: dict) -> list[dict]:
    """Каждой акции — фьючерс с ближайшей экспирацией (не раньше MIN_DAYS, не вечный)."""
    best: dict[str, dict] = {}
    for f in ref["futures"]:
        d = days_left(f["expiration"])
        if d < MIN_DAYS or d > 365 * 5 or not f["size"] or not f["rub_per_price"]:
            continue
        if f["share"] not in best or f["expiration"] < best[f["share"]]["expiration"]:
            best[f["share"]] = f
    return list(best.values())


def annual_pct(share_rub: float, fut_rub: float, margin: float, days: float, contango: bool) -> float:
    """margin — ГО на 1 контракт в нужную сторону. Контанго: деньги — акции + ГО.
    Бэквордация: обеспечение шорта (SHORT_MARGIN_PCT от суммы шорта) + ГО, и за перенос шорта платим SHORT_FEE_PCT_YEAR годовых до экспирации."""
    days = max(days, 1)
    commission = 2 * (share_rub * SHARE_COMMISSION_PCT + fut_rub * FUTURE_COMMISSION_PCT) / 100
    slippage = (share_rub + fut_rub) * SLIPPAGE_PCT / 100
    if contango:
        gross, capital, short_fee = fut_rub - share_rub, share_rub + margin, 0.0
    else:
        gross = share_rub - fut_rub
        capital = share_rub * SHORT_MARGIN_PCT / 100 + margin
        short_fee = share_rub * SHORT_FEE_PCT_YEAR / 100 * days / 365
    if capital <= 0:
        return 0.0
    return (gross - commission - slippage - short_fee) / capital * 365 / days * 100


def best(share_bid: float, share_ask: float, fut_bid: float, fut_ask: float,
         margin_buy: float, margin_sell: float, days: float, can_short: bool) -> tuple[float, str]:
    """Лучшее из доступных направлений по исполнимым ценам (рубли на 1 контракт):
    контанго — акции по аску, фьючерс по биду; бэквордация — наоборот.
    Акцию без шорта у брокера (short_enabled_flag) — только контанго."""
    cont = annual_pct(share_ask, fut_bid, margin_sell, days, contango=True)   # фьючерс продаём
    if not can_short:
        return cont, "конт"
    back = annual_pct(share_bid, fut_ask, margin_buy, days, contango=False)   # фьючерс покупаем
    return (cont, "конт") if cont >= back else (back, "бэкв")


async def trading(c, uids: list[str]) -> set[str]:
    """uid, по которым идут нормальные торги и доступны рыночные заявки."""
    live = set()
    for i in range(0, len(uids), STATUS_CHUNK):
        chunk = uids[i:i + STATUS_CHUNK]
        resp = await slow(lambda: c.market_data.get_trading_statuses(instrument_ids=chunk))
        live |= {x.instrument_uid for x in resp.trading_statuses
                 if x.trading_status == SecurityTradingStatus.SECURITY_TRADING_STATUS_NORMAL_TRADING
                 and x.market_order_available_flag}
    return live


async def top_of_book(c, uid: str) -> tuple[float, float] | None:
    """(лучший бид, лучший аск) или None, если одной из сторон нет."""
    ob = await slow(lambda: c.market_data.get_order_book(instrument_id=uid, depth=1))
    if not ob.bids or not ob.asks:
        return None
    return q(ob.bids[0].price), q(ob.asks[0].price)


async def by_books(c, rows: list[dict]) -> int:
    """Пересчитать строки по стаканам, где обе ноги торгуются; вернуть, сколько удалось."""
    live = await trading(c, [u for r in rows for u in (r["f"]["share_uid"], r["f"]["uid"])])
    done = 0
    for r in rows:
        f = r["f"]
        if f["share_uid"] not in live or f["uid"] not in live:
            continue
        sb = await top_of_book(c, f["share_uid"])
        fb = await top_of_book(c, f["uid"]) if sb else None
        if not sb or not fb:
            continue
        s_bid, s_ask = sb[0] * f["size"], sb[1] * f["size"]
        f_bid, f_ask = fb[0] * f["rub_per_price"], fb[1] * f["rub_per_price"]
        r["pct"], r["side"] = best(s_bid, s_ask, f_bid, f_ask, f["margin_buy"], f["margin_sell"],
                                   r["days"], f["share_short"])
        r["basis"] = ((f_bid + f_ask) / (s_bid + s_ask) - 1) * 100
        r["exact"] = True
        done += 1
    return done


async def scan(c) -> None:
    ref = await reference(c)
    pairs = nearest_futures(ref)
    prices = await last_prices(c, [u for f in pairs for u in (f["share_uid"], f["uid"])])
    rows = []
    for f in pairs:
        sp, fp = prices.get(f["share_uid"]), prices.get(f["uid"])
        if not sp or not fp:
            continue
        share_rub, fut_rub = sp * f["size"], fp * f["rub_per_price"]
        days = days_left(f["expiration"])
        pct, side = best(share_rub, share_rub, fut_rub, fut_rub, f["margin_buy"], f["margin_sell"],
                         days, f["share_short"])
        rows.append({"f": f, "pct": pct, "side": side, "days": days, "exact": False,
                     "basis": (fut_rub / share_rub - 1) * 100})
    rows.sort(key=lambda r: -r["pct"])

    cand = [r for r in rows if r["pct"] >= THRESHOLD - PREFILTER_PCT_YEAR][:MAX_BOOKS]
    live = await by_books(c, cand) if cand else 0
    rows.sort(key=lambda r: -r["pct"])
    shown = rows[:TOP]

    divs = await dividends.refresh(c, {r["f"]["share"]: r["f"]["share_uid"] for r in shown})

    print(f"\n{datetime.now(MSK):%H:%M:%S}  пар: {len(rows)}, по стаканам: {live} из {len(cand)}, "
          f"порог {THRESHOLD:g}% годовых")
    if cand and not live:
        print("    торги сейчас не идут — стаканов нет, всё по последним ценам")
    for r in shown:
        f = r["f"]
        div = dividends.reason(divs, f["share"], f["expiration"])
        mark = "ДИВ" if div else (">>>" if r["exact"] and r["pct"] >= THRESHOLD else "   ")
        approx = " " if r["exact"] else "≈"
        print(f"{mark} {f['share']:6} {f['ticker']:6} {r['side']} базис {r['basis']:+6.2f}% "
              f"дней {r['days']:4.0f} {approx}{r['pct']:+6.1f}% год." + (f"  [{div}]" if div else ""))


if __name__ == "__main__":
    setup_console()
    run_forever(scan, once="once" in sys.argv[1:])
