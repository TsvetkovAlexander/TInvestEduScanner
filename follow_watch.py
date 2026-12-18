"""Слежение за сделками на счетах автоследования — сообщения в консоль.

python follow_watch.py            — следить постоянно
python follow_watch.py accounts   — список счетов токенов
python follow_watch.py once       — текущий состав счетов

Токены: TINVEST_TOKEN_FOLLOW (пусто — TINVEST_TOKEN), TINVEST_TOKEN_FOLLOW2, 3, …
Счета: FOLLOW_ACCOUNTS{N}=счёт:AUM_млн[:название],… ; пусто — все счета этого токена.

Изменения приходят по стриму позиций (без опроса). Когда счёт затих на DEBOUNCE_SEC,
берётся портфель и сравнивается с прошлым снимком (data/follow_snapshots.json).
"""
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from common import DATA_DIR, TOKEN, client, setup_console, slow
from follow_calc import Snapshot, composition, diff, num, report, rub, snapshot_from_portfolio

DEBOUNCE_SEC = 20
SNAPSHOTS = DATA_DIR / "follow_snapshots.json"


@dataclass
class Strategy:
    account_id: str
    aum_rub: float
    name: str


def parse_accounts(raw: str) -> list[Strategy]:
    out = []
    for item in filter(None, (x.strip() for x in raw.split(","))):
        parts = [p.strip() for p in item.split(":", 2)]
        aum = float(parts[1]) * 1e6 if len(parts) > 1 and parts[1] else 0.0
        out.append(Strategy(parts[0], aum, parts[2] if len(parts) > 2 else ""))
    return out


def groups() -> list[tuple[str, list[Strategy]]]:
    """(токен, счета) для TINVEST_TOKEN_FOLLOW, TINVEST_TOKEN_FOLLOW2, …"""
    out, n = [], 1
    while True:
        label = "" if n == 1 else str(n)
        token = os.getenv(f"TINVEST_TOKEN_FOLLOW{label}", "").strip() or (TOKEN if n == 1 else "")
        if not token:
            return out
        out.append((token, parse_accounts(os.getenv(f"FOLLOW_ACCOUNTS{label}", ""))))
        n += 1


def load_snaps() -> dict[str, Snapshot]:
    try:
        return {a: Snapshot.from_json(d)
                for a, d in json.loads(SNAPSHOTS.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError):
        return {}


def save_snaps(snaps: dict[str, Snapshot]) -> None:
    try:
        raw = json.loads(SNAPSHOTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    raw.update({a: s.to_json() for a, s in snaps.items()})
    DATA_DIR.mkdir(exist_ok=True)
    SNAPSHOTS.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")


class Watcher:
    def __init__(self, c, strategies: list[Strategy]):
        self.c = c
        self.strategies = {s.account_id: s for s in strategies}
        self.snaps = load_snaps()
        self.dirty: dict[str, float] = {}
        self.point_value: dict[str, float] = {}

    async def fill_accounts(self) -> None:
        """Без FOLLOW_ACCOUNTS — все счета токена; имена — из GetAccounts."""
        accounts = (await slow(self.c.users.get_accounts)).accounts
        if not self.strategies:
            self.strategies = {a.id: Strategy(a.id, 0.0, a.name) for a in accounts}
        names = {a.id: a.name for a in accounts}
        for s in self.strategies.values():
            s.name = s.name or names.get(s.account_id, s.account_id)

    async def portfolio(self, account: str) -> Snapshot:
        resp = await slow(lambda: self.c.operations.get_portfolio(account_id=account))
        for p in resp.positions:
            uid = p.instrument_uid or p.figi
            if p.instrument_type == "futures" and uid not in self.point_value:
                m = await slow(lambda: self.c.instruments.get_futures_margin(instrument_id=uid))
                step = num(m.min_price_increment)
                self.point_value[uid] = num(m.min_price_increment_amount) / step if step else 1.0
        return snapshot_from_portfolio(resp, self.point_value,
                                       datetime.now(timezone.utc).isoformat(timespec="seconds"))

    async def check(self, account: str) -> None:
        st = self.strategies[account]
        snap = await self.portfolio(account)
        old = self.snaps.get(account)
        self.snaps[account] = snap
        save_snaps(self.snaps)
        if old is None:
            print(f"\nНачинаю следить за «{st.name}». Счёт: {rub(snap.total)}. {composition(snap)}")
            return
        changes = diff(old, snap)
        if changes:
            print(f"\n{datetime.now():%H:%M:%S} " + report(st.name, st.aum_rub, old, snap, changes))

    async def stream(self) -> None:
        while True:
            try:
                async for resp in self.c.operations_stream.positions_stream(
                        accounts=list(self.strategies), ping_delay_ms=60_000):
                    if resp.subscriptions:          # подключились — сверить все счета
                        for a in self.strategies:
                            self.dirty.setdefault(a, 0.0)
                    elif resp.position:
                        self.dirty[resp.position.account_id] = time.monotonic()
            except Exception as exc:
                print(f"Стрим позиций оборвался ({exc!r}), переподключение через 30 с")
                await asyncio.sleep(30)

    async def process(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            for a in [a for a, t in self.dirty.items() if now - t >= DEBOUNCE_SEC]:
                self.dirty.pop(a)
                try:
                    await self.check(a)
                except Exception as exc:
                    print(f"Портфель {a} не получен: {exc!r}")

    async def run(self) -> None:
        await self.fill_accounts()
        print("Слежу за: " + ", ".join(s.name for s in self.strategies.values()))
        await asyncio.gather(self.stream(), self.process())


async def main(command: str) -> None:
    gs = groups()
    if not gs:
        sys.exit("Не задан ни TINVEST_TOKEN_FOLLOW, ни TINVEST_TOKEN")

    async def one(token: str, strategies: list[Strategy]) -> None:
        async with client(token) as c:
            w = Watcher(c, strategies)
            if command == "accounts":
                for a in (await slow(c.users.get_accounts)).accounts:
                    print(f"  {a.id}  {a.type.name.replace('ACCOUNT_TYPE_', ''):<12} {a.name}")
            elif command == "once":
                await w.fill_accounts()
                for st in w.strategies.values():
                    snap = await w.portfolio(st.account_id)
                    print(f"\n«{st.name}» ({st.account_id}). Счёт: {rub(snap.total)}. {composition(snap)}")
            else:
                await w.run()

    if command == "run":
        await asyncio.gather(*(one(t, s) for t, s in gs))
    else:
        for t, s in gs:
            await one(t, s)


if __name__ == "__main__":
    setup_console()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd not in ("run", "once", "accounts"):
        sys.exit(__doc__)
    try:
        asyncio.run(main(cmd))
    except KeyboardInterrupt:
        print("\nОстановлено.")
