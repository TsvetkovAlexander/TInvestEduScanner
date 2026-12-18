"""Вечный фьючерс IMOEXF ↔ корзина акций индекса IMOEX.

python imoexf_scan.py        — проход раз в SCAN_SEC секунд
python imoexf_scan.py once   — один проход

Совсем просто: цена IMOEXF против последнего значения индекса IMOEX, минус комиссии
на вход и выход. Корзина — веса с ISS MOEX, лоты под CONTRACTS фьючерсов. Без стаканов,
планок, статусов торгов, шорта и проверки точности корзины; заявок не отправляет.

Фьючерс дороже индекса → продать фьючерс, купить корзину; дешевле — наоборот.
"""
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime

from t_tech.invest.schemas import IndicativesRequest

from common import (DATA_DIR, FUTURE_COMMISSION_PCT, MSK, SHARE_COMMISSION_PCT, q, last_prices,
                    reference, run_forever, setup_console, slow)

THRESHOLD = float(os.getenv("IMOEXF_THRESHOLD_PCT", 0.2))
CONTRACTS = int(os.getenv("CONTRACTS", 10))
TOP = 10
ISS_URL = ("https://iss.moex.com/iss/statistics/engines/stock/markets/index/analytics/"
           "IMOEX.json?iss.meta=off&limit=100&start={start}")
IMOEXF_FILE = DATA_DIR / "imoexf.json"


def index_weights() -> dict[str, float]:
    """Веса IMOEX с ISS MOEX, раз в день (data/weights.json)."""
    cache = DATA_DIR / "weights.json"
    if cache.exists():
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if saved["date"] == date.today().isoformat():
            return saved["weights"]
    weights, start = {}, 0
    while True:
        with urllib.request.urlopen(ISS_URL.format(start=start), timeout=15) as resp:
            block = json.load(resp)["analytics"]
        if not block["data"]:
            break
        cols = block["columns"]
        t, w = cols.index("ticker"), cols.index("weight")
        for row in block["data"]:
            weights[row[t]] = float(row[w])
        start += len(block["data"])
    total = sum(weights.values())
    weights = {t: w / total for t, w in weights.items()}
    DATA_DIR.mkdir(exist_ok=True)
    cache.write_text(json.dumps({"date": date.today().isoformat(), "weights": weights},
                                ensure_ascii=False, indent=1), encoding="utf-8")
    return weights


async def imoexf(c) -> dict:
    """uid IMOEXF, рублей за пункт и uid индекса IMOEX (кэш на 12 ч)."""
    if IMOEXF_FILE.exists():
        saved = json.loads(IMOEXF_FILE.read_text(encoding="utf-8"))
        if time.time() - saved["saved_at"] < 12 * 3600:
            return saved
    fut = next(f for f in (await slow(c.instruments.futures)).instruments if f.ticker == "IMOEXF")
    idx = next(i for i in (await slow(lambda: c.instruments.indicatives(IndicativesRequest()))).instruments
               if i.ticker == "IMOEX")
    data = {"saved_at": time.time(), "future_uid": fut.uid, "index_uid": idx.uid,
            "rub_per_point": q(fut.min_price_increment_amount) / q(fut.min_price_increment)}
    DATA_DIR.mkdir(exist_ok=True)
    IMOEXF_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


async def scan(c) -> None:
    info = await imoexf(c)
    shares = {s["ticker"]: s for s in (await reference(c))["shares"].values()}
    weights = {t: w for t, w in index_weights().items() if t in shares}
    uids = [info["future_uid"], info["index_uid"]] + [shares[t]["uid"] for t in weights]
    prices = await last_prices(c, uids)
    fut, index = prices.get(info["future_uid"]), prices.get(info["index_uid"])
    if not fut or not index:
        print("Нет цены IMOEXF или индекса")
        return
    spread = (fut / index - 1) * 100
    costs = 2 * (SHARE_COMMISSION_PCT + FUTURE_COMMISSION_PCT)
    net = abs(spread) - costs
    side = "продать IMOEXF, купить корзину" if spread > 0 else "купить IMOEXF, шорт корзины"
    mark = ">>>" if net >= THRESHOLD else "   "
    print(f"\n{datetime.now(MSK):%H:%M:%S}  IMOEXF {fut:.2f}  IMOEX {index:.2f}")
    print(f"{mark} спред {spread:+.3f}%, после комиссий {net:+.3f}% (порог {THRESHOLD:g}%) — {side}")

    notional = CONTRACTS * info["rub_per_point"] * index
    basket = []
    for t, w in sorted(weights.items(), key=lambda x: -x[1]):
        p = prices.get(shares[t]["uid"])
        if p:
            lot_rub = p * shares[t]["lot"]
            basket.append((t, w, round(w * notional / lot_rub), lot_rub))
    print(f"Корзина на {CONTRACTS} контр. (~{notional:,.0f} ₽), крупнейшие:".replace(",", " "))
    for t, w, lots, lot_rub in basket[:TOP]:
        print(f"    {t:6} вес {w * 100:5.2f}%  {lots:5d} лот. ≈ {lots * lot_rub:,.0f} ₽".replace(",", " "))


if __name__ == "__main__":
    setup_console()
    run_forever(scan, once="once" in sys.argv[1:])
