"""Чистая логика без сети: снимок портфеля, разница между снимками, текст сообщения.

Идея оценки: счёт автоследования копирует портфель стратегии пропорционально. Если на
нашем счёте продали 1 из 5 акций и это 1.2% портфеля, то по всей стратегии продано
≈ 1.2% × AUM, а оставшиеся 4 акции (4.8% портфеля) — это ≈ 4.8% × AUM, которые ещё
могут продать. Точность — один лот на нашем счёте.
"""
from dataclasses import asdict, dataclass, field


def num(v) -> float:
    """Quotation / MoneyValue → float."""
    return v.units + v.nano / 1e9 if v is not None else 0.0


@dataclass
class Holding:
    uid: str
    ticker: str
    kind: str        # share / bond / etf / futures / …
    qty: float       # штук (не лотов)
    lot: float       # штук в лоте
    price: float     # руб. за 1 шт (фьючерсы — номинал контракта)

    @property
    def value(self) -> float:
        return self.qty * self.price


@dataclass
class Snapshot:
    total: float
    cash: float
    holdings: dict[str, Holding] = field(default_factory=dict)
    at: str = ""

    def to_json(self) -> dict:
        return {"total": self.total, "cash": self.cash, "at": self.at,
                "holdings": [asdict(h) for h in self.holdings.values()]}

    @classmethod
    def from_json(cls, d: dict) -> "Snapshot":
        hs = [Holding(**h) for h in d.get("holdings", [])]
        return cls(d["total"], d["cash"], {h.uid: h for h in hs}, d.get("at", ""))


def snapshot_from_portfolio(resp, point_value: dict[str, float], at: str = "") -> Snapshot:
    """PortfolioResponse → Snapshot. point_value — руб. за 1 пункт цены фьючерса."""
    cash, holdings = 0.0, {}
    for p in resp.positions:
        qty = num(p.quantity)
        if p.instrument_type == "currency":
            cash += qty * (num(p.current_price) or 1.0)
            continue
        if not qty:
            continue
        uid = p.instrument_uid or p.figi
        price = num(p.current_price) + num(p.current_nkd)
        if p.instrument_type == "futures":
            price *= point_value.get(uid, 1.0)
        lots = num(p.quantity_lots)
        holdings[uid] = Holding(uid, p.ticker or p.figi, p.instrument_type, qty,
                                abs(qty / lots) if lots else 1.0, price)
    return Snapshot(num(resp.total_amount_portfolio), cash, holdings, at)


@dataclass
class Change:
    ticker: str
    qty_before: float
    qty_after: float
    price: float
    lot: float

    @property
    def delta(self) -> float:
        return self.qty_after - self.qty_before


def diff(before: Snapshot, after: Snapshot) -> list[Change]:
    """Изменившиеся количества; крупные сделки — первыми."""
    out = []
    for uid in before.holdings.keys() | after.holdings.keys():
        b, a = before.holdings.get(uid), after.holdings.get(uid)
        qb, qa = (b.qty if b else 0.0), (a.qty if a else 0.0)
        if abs(qa - qb) < 1e-9:
            continue
        ref = a or b
        out.append(Change(ref.ticker, qb, qa, ref.price, ref.lot))
    out.sort(key=lambda c: -abs(c.delta) * c.price)
    return out


def rub(x: float) -> str:
    a = abs(x)
    if a >= 1e9:
        return f"{x / 1e9:.2f} млрд ₽"
    if a >= 1e6:
        return f"{x / 1e6:.1f} млн ₽"
    if a >= 1e3:
        return f"{x / 1e3:.0f} тыс ₽"
    return f"{x:.0f} ₽"


def pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def describe(c: Change, before: Snapshot, after: Snapshot, aum: float) -> str:
    base = before.total or after.total
    share = abs(c.delta) * c.price / base if base else 0.0
    left = c.qty_after * c.price / after.total if after.total else 0.0
    by_aum = f" ≈ {rub(share * aum)} по стратегии" if aum else ""
    side = "Покупка" if c.delta > 0 else "Продажа"
    lines = [f"{side} {c.ticker}: {abs(c.delta):g} шт ({c.qty_before:g} → {c.qty_after:g}), "
             f"≈ {c.price:g} ₽/шт",
             f"   Сделка: {pct(share)} портфеля{by_aum}"]
    if c.delta < 0 and c.qty_after > 0:
        lines.append(f"   Осталось {pct(left)} портфеля"
                     + (f" ≈ {rub(left * aum)} ещё могут продать" if aum else ""))
    return "\n".join(lines)


def composition(snap: Snapshot, top: int = 10) -> str:
    if not snap.total:
        return "Портфель пуст."
    hs = sorted(snap.holdings.values(), key=lambda h: -abs(h.value))[:top]
    parts = [f"{h.ticker} {pct(h.value / snap.total)}" for h in hs]
    return f"Состав: {' · '.join(parts) or '—'}; деньги {pct(snap.cash / snap.total)}"


def report(name: str, aum: float, before: Snapshot, after: Snapshot, changes: list[Change]) -> str:
    head = f"Автоследование «{name}»" + (f", AUM {rub(aum)}" if aum else "")
    body = "\n".join(describe(c, before, after, aum) for c in changes)
    return f"{head}\n{body}\nСчёт: {rub(after.total)}. {composition(after)}"
