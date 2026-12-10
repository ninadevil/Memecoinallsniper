"""
Ultra-Sniper – TESTMODUS (Paper Trading)

Liest jeden neuen pump.fun-Coin und jeden Kauf/Verkauf live über PumpPortal mit.
Holder, größter Holder, Liquidität und Kurs werden selbst aus den Trades berechnet
(kein Warten auf DEX Screener / RugCheck).

Regeln (alle per /set änderbar):
- Coin höchstens 2 Minuten alt
- Liquidität (echtes SOL in der Bonding Curve) mindestens 1.000 $
- höchstens 15 Holder, größter Holder höchstens 30 %
- nicht kaufen, wenn der Entwickler schon verkauft hat
- Einsatz 0,2 SOL, jeden Coin nur einmal
- +18 % Kurs -> 90 % verkaufen, Rest = Moonbag
- Moonbag macht nochmal 5x -> 90 % davon verkaufen, Rest nur noch manuell
- Stop-Loss -10 %, Zeit-Stopp nach 5 Minuten (beides nur vor der Gewinnmitnahme)

Es wird KEIN echtes Geld bewegt und KEIN Private Key benötigt.
"""

import asyncio
import html
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import websockets
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("websockets").setLevel(logging.WARNING)
log = logging.getLogger("ultrasniper")

TZ = ZoneInfo("Europe/Berlin")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
STATE_FILE = DATA_DIR / "state.json"

PUMPPORTAL_WS = "wss://pumpportal.fun/api/data"
DEX = "https://api.dexscreener.com"
SOL_MINT = "So11111111111111111111111111111111111111112"

PUMP_TOTAL_SUPPLY = 1_000_000_000   # jeder pump.fun-Coin hat 1 Mrd. Stück
VIRTUAL_SOL_START = 30.0            # virtuelles SOL, mit dem jede Bonding Curve startet
STALE_SECONDS = 60                  # keine Trades mehr über PumpPortal -> Kurs über DEX Screener holen

SETTINGS_VERSION = 1
DEFAULT_SETTINGS = {
    # Konto / Risiko
    "trade_size_sol": 0.2,
    "start_balance_sol": 10.0,
    "max_open_positions": 50,
    "max_trades_per_day": 100,
    # Kauf-Regeln
    "max_age_s": 120,
    "min_liquidity_usd": 1000.0,
    "max_holders": 15,
    "min_holders": 0,
    "max_top_holder_pct": 30.0,
    "block_dev_sold": 1,
    # Verkauf
    "tp_price_pct": 18.0,
    "tp_sell_pct": 90.0,
    "tp4_moon_x": 5.0,
    "tp4_sell_pct": 90.0,
    "stop_loss_pct": 10.0,
    "time_stop_min": 5.0,
    # Simulation (zusätzlich zur echten Kursbewegung auf der Bonding Curve)
    "fee_pct": 1.0,
    "slippage_pct": 1.0,
    # Täglicher Hinweis
    "daily_report_hour": 9,
}

SETTING_LABELS = {
    "trade_size_sol": "Einsatz pro Kauf (SOL)",
    "start_balance_sol": "Startguthaben Test (SOL)",
    "max_open_positions": "Max. aktive Positionen (ohne Moonbags)",
    "max_trades_per_day": "Max. Käufe pro Tag",
    "max_age_s": "Coin max. Alter (Sekunden)",
    "min_liquidity_usd": "Min. Liquidität ($, echtes SOL in der Curve)",
    "max_holders": "Max. Anzahl Holder",
    "min_holders": "Min. Anzahl Holder",
    "max_top_holder_pct": "Größter Holder max. (%)",
    "block_dev_sold": "Nicht kaufen wenn Entwickler verkauft hat (1/0)",
    "tp_price_pct": "Gewinnmitnahme ab Kurs-Plus (%)",
    "tp_sell_pct": "Gewinnmitnahme: verkaufen (%)",
    "tp4_moon_x": "Moonbag-Verkauf bei (x)",
    "tp4_sell_pct": "Moonbag-Verkauf: davon (%)",
    "stop_loss_pct": "Stop-Loss (%, 0 = aus)",
    "time_stop_min": "Zeit-Stopp (min, 0 = aus)",
    "fee_pct": "Simulierte Gebühren (%)",
    "slippage_pct": "Zusätzlicher Slippage (%)",
    "daily_report_hour": "Täglicher Hinweis um (Uhr)",
}


def bump(d: dict, key: str, n: int = 1):
    d[key] = d.get(key, 0) + n


def new_stats() -> dict:
    return {"since": time.time(), "found": 0, "bought": 0, "rejected": {}, "expired": {}}


# --------------------------------------------------------------------------- Bonding-Curve-Mathe

def spot_price(v_sol: float, v_tokens: float) -> float:
    return v_sol / v_tokens if v_tokens else 0.0


def curve_buy(v_sol: float, v_tokens: float, sol_in: float) -> float:
    """Wie viele Token bekommt man für sol_in (konstantes Produkt)."""
    if v_sol <= 0 or v_tokens <= 0:
        return 0.0
    return v_tokens - (v_sol * v_tokens) / (v_sol + sol_in)


def curve_sell(v_sol: float, v_tokens: float, tokens_in: float) -> float:
    """Wie viel SOL bekommt man für tokens_in (konstantes Produkt)."""
    if v_sol <= 0 or v_tokens <= 0:
        return 0.0
    return v_sol - (v_sol * v_tokens) / (v_tokens + tokens_in)


# --------------------------------------------------------------------------- Zustand

class State:
    def __init__(self, path: Path):
        self.path = path
        self.settings = dict(DEFAULT_SETTINGS)
        self.paused = False
        self.balance_sol = None
        self.positions = {}
        self.history = []
        self.day = {"date": "", "buys": 0}
        self.bought = {}
        self.last_report = ""
        self.stats = new_stats()
        self.load()

    def load(self):
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                if data.get("settings_version") == SETTINGS_VERSION:
                    self.settings.update({k: v for k, v in data.get("settings", {}).items() if k in DEFAULT_SETTINGS})
                else:
                    data = {}
                self.paused = data.get("paused", False)
                self.balance_sol = data.get("balance_sol")
                self.positions = data.get("positions", {})
                self.history = data.get("history", [])
                self.day = data.get("day", self.day)
                self.bought = data.get("bought", {})
                self.last_report = data.get("last_report", "")
                self.stats = data.get("stats") or new_stats()
            except Exception:
                log.exception("Zustand konnte nicht geladen werden – starte neu")
        if self.balance_sol is None:
            self.balance_sol = float(self.settings["start_balance_sol"])

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 30 * 86400
        self.bought = {m: t for m, t in self.bought.items() if t > cutoff}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "settings_version": SETTINGS_VERSION, "settings": self.settings, "paused": self.paused,
            "balance_sol": self.balance_sol, "positions": self.positions, "history": self.history[-500:],
            "day": self.day, "bought": self.bought, "last_report": self.last_report, "stats": self.stats,
        }))
        tmp.replace(self.path)

    def buys_today(self) -> int:
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        if self.day.get("date") != today:
            self.day = {"date": today, "buys": 0}
        return self.day["buys"]

    def reset(self):
        self.balance_sol = float(self.settings["start_balance_sol"])
        self.positions, self.history, self.bought = {}, [], {}
        self.day = {"date": "", "buys": 0}
        self.stats = new_stats()


# --------------------------------------------------------------------------- Engine

class Engine:
    def __init__(self, state: State, client, notify):
        self.state = state
        self.client = client
        self.notify_fn = notify
        self.watch = {}            # mint -> Kandidat (nur im Speicher, max. 2 min)
        self.ws = None
        self.ws_lock = asyncio.Lock()
        self.connected = False
        self.sol_usd = 0.0
        self.sol_ts = 0.0
        self.last_save = 0.0
        self.last_dex_poll = 0.0
        self.dirty = False
        self.tasks = set()

    @property
    def s(self):
        return self.state.settings

    # ---------- Hilfen
    def spawn(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def notify(self, text: str):
        self.spawn(self.notify_fn(text))

    async def send(self, payload: dict):
        if not self.ws:
            return
        try:
            async with self.ws_lock:
                await self.ws.send(json.dumps(payload))
        except Exception as e:
            log.warning("Senden an PumpPortal fehlgeschlagen: %s", e)

    async def refresh_sol_price(self):
        if time.time() - self.sol_ts < 60 and self.sol_usd:
            return
        try:
            r = await self.client.get(f"{DEX}/tokens/v1/solana/{SOL_MINT}", timeout=10)
            r.raise_for_status()
            pairs = [p for p in r.json() or [] if (p.get("baseToken") or {}).get("address") == SOL_MINT]
            pairs.sort(key=lambda p: -float((p.get("liquidity") or {}).get("usd") or 0))
            if pairs and float(pairs[0].get("priceUsd") or 0):
                self.sol_usd, self.sol_ts = float(pairs[0]["priceUsd"]), time.time()
        except Exception as e:
            log.warning("SOL-Kurs: %s", e)

    def can_buy(self) -> str | None:
        if self.state.paused:
            return "pausiert"
        active = sum(1 for p in self.state.positions.values() if p.get("stage", 0) == 0)
        if active >= self.s["max_open_positions"]:
            return "max. Positionen erreicht"
        if self.state.buys_today() >= self.s["max_trades_per_day"]:
            return "Tageslimit erreicht"
        if self.state.balance_sol < self.s["trade_size_sol"]:
            return "Testguthaben zu niedrig"
        return None

    # ---------- Ereignisse von PumpPortal
    async def on_message(self, data: dict):
        mint = data.get("mint")
        if not mint:
            return
        tx = data.get("txType")
        if tx == "create":
            await self.on_create(mint, data)
        elif tx in ("buy", "sell"):
            await self.on_trade(mint, data)

    async def on_create(self, mint: str, d: dict):
        st = self.state
        st.stats["found"] = st.stats.get("found", 0) + 1
        if mint in st.bought or mint in self.watch:
            return
        creator = d.get("traderPublicKey", "")
        c = {
            "mint": mint, "symbol": d.get("symbol", "?"), "name": d.get("name", ""), "creator": creator,
            "created": time.time(), "v_sol": float(d.get("vSolInBondingCurve") or 0),
            "v_tokens": float(d.get("vTokensInBondingCurve") or 0), "balances": {}, "dev_sold": False,
            "why": "noch keine Trades", "buys": 0, "sells": 0,
        }
        initial = float(d.get("initialBuy") or d.get("tokenAmount") or 0)
        if creator and initial > 0:
            c["balances"][creator] = initial
        self.watch[mint] = c
        await self.send({"method": "subscribeTokenTrade", "keys": [mint]})
        await self.evaluate(c)

    async def on_trade(self, mint: str, d: dict):
        v_sol = float(d.get("vSolInBondingCurve") or 0)
        v_tok = float(d.get("vTokensInBondingCurve") or 0)
        pos = self.state.positions.get(mint)
        if pos:
            if v_sol and v_tok:
                pos["v_sol"], pos["v_tokens"] = v_sol, v_tok
                pos["src"], pos["last_event"] = "curve", time.time()
            await self.check_position(mint, pos)
            return
        c = self.watch.get(mint)
        if not c:
            return
        if v_sol and v_tok:
            c["v_sol"], c["v_tokens"] = v_sol, v_tok
        trader = d.get("traderPublicKey", "")
        amount = float(d.get("tokenAmount") or 0)
        if d.get("txType") == "buy":
            c["buys"] += 1
        else:
            c["sells"] += 1
            if trader and trader == c["creator"]:
                c["dev_sold"] = True
        if trader:
            if d.get("newTokenBalance") is not None:
                c["balances"][trader] = float(d["newTokenBalance"])
            else:
                sign = 1 if d.get("txType") == "buy" else -1
                c["balances"][trader] = max(c["balances"].get(trader, 0.0) + sign * amount, 0.0)
        await self.evaluate(c)

    # ---------- Kauf-Entscheidung
    def candidate_metrics(self, c: dict):
        holders = [b for b in c["balances"].values() if b > 1e-6]
        top_pct = max(holders) / PUMP_TOTAL_SUPPLY * 100 if holders else 0.0
        liq_usd = max(c["v_sol"] - VIRTUAL_SOL_START, 0.0) * self.sol_usd
        return len(holders), top_pct, liq_usd

    async def evaluate(self, c: dict):
        s, st = self.s, self.state
        mint = c["mint"]
        age = time.time() - c["created"]
        if age > s["max_age_s"]:
            return  # Ablauf erledigt housekeeping()
        if s["block_dev_sold"] and c["dev_sold"]:
            await self.drop(mint, "Entwickler hat verkauft", final=True)
            return
        n_holders, top_pct, liq = self.candidate_metrics(c)
        if n_holders > s["max_holders"]:
            await self.drop(mint, "zu viele Holder", final=True)
            return
        if not self.sol_usd:
            c["why"] = "SOL-Kurs noch unbekannt"
            return
        if liq < s["min_liquidity_usd"]:
            c["why"] = "Liquidität zu niedrig"
            return
        if n_holders < s["min_holders"]:
            c["why"] = "zu wenige Holder"
            return
        if top_pct > s["max_top_holder_pct"]:
            c["why"] = "größter Holder über Grenze"
            return
        blocked = self.can_buy()
        if blocked:
            c["why"] = f"Limit: {blocked}"
            return
        self.watch.pop(mint, None)
        await self.buy(c, n_holders, top_pct, liq, age)

    async def drop(self, mint: str, reason: str, final: bool):
        c = self.watch.pop(mint, None)
        if not c:
            return
        bump(self.state.stats["rejected" if final else "expired"], reason)
        self.dirty = True
        if mint not in self.state.positions:
            await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})

    async def buy(self, c: dict, n_holders: int, top_pct: float, liq: float, age: float):
        s, st = self.s, self.state
        size = float(s["trade_size_sol"])
        sol_in = size * (1 - s["fee_pct"] / 100)
        tokens = curve_buy(c["v_sol"], c["v_tokens"], sol_in) * (1 - s["slippage_pct"] / 100)
        if tokens <= 0:
            c["why"] = "Kurve ungültig"
            return
        entry = spot_price(c["v_sol"], c["v_tokens"])
        st.balance_sol -= size
        st.bought[c["mint"]] = time.time()
        st.buys_today()
        st.day["buys"] += 1
        st.stats["bought"] = st.stats.get("bought", 0) + 1
        pos = {
            "mint": c["mint"], "symbol": c["symbol"], "name": c["name"], "creator": c["creator"],
            "entry_price": entry, "tokens": tokens, "cost_sol": size, "opened": time.time(),
            "stage": 0, "taken_sol": 0.0, "v_sol": c["v_sol"], "v_tokens": c["v_tokens"],
            "src": "curve", "last_event": time.time(), "dex_price": 0.0,
            "last_value": 0.0, "last_change": 0.0, "peak_change": 0.0, "moon_base": 0.0,
        }
        pos["last_value"] = self.value_of(pos, tokens)
        st.positions[c["mint"]] = pos
        self.dirty = True
        eff = size / tokens if tokens else 0
        self.notify(
            f"🟢 <b>TEST-KAUF {html.escape(c['symbol'])}</b> – {html.escape(c['name'])}\n"
            f"Alter {age:.0f} s · {n_holders} Holder · größter {top_pct:.0f} % · Liq ${liq:,.0f}\n"
            f"Einsatz {size:g} SOL · Preis-Einfluss eigener Kauf {(eff / entry - 1) * 100 if entry else 0:.1f} %\n"
            f"<a href=\"https://pump.fun/coin/{c['mint']}\">pump.fun</a> · "
            f"<a href=\"https://dexscreener.com/solana/{c['mint']}\">DEX Screener</a>"
        )

    # ---------- Positionen
    def value_of(self, pos: dict, tokens: float) -> float:
        s = self.s
        k = (1 - s["fee_pct"] / 100) * (1 - s["slippage_pct"] / 100)
        if pos["src"] == "curve":
            return curve_sell(pos["v_sol"], pos["v_tokens"], tokens) * k
        return tokens * pos.get("dex_price", 0.0) * k

    def current_price(self, pos: dict) -> float:
        if pos["src"] == "curve":
            return spot_price(pos["v_sol"], pos["v_tokens"])
        return pos.get("dex_price", 0.0)

    async def check_position(self, mint: str, pos: dict):
        s = self.s
        price = self.current_price(pos)
        if price <= 0:
            return
        change = (price / pos["entry_price"] - 1) * 100
        pos["last_change"] = change
        pos["peak_change"] = max(pos.get("peak_change", 0.0), change)
        pos["last_value"] = self.value_of(pos, pos["tokens"])
        self.dirty = True

        if pos["stage"] == 0:
            if change >= s["tp_price_pct"]:
                await self.partial_sell(mint, pos, s["tp_sell_pct"], 3, f"🎯 +{change:.0f} % erreicht")
                if mint in self.state.positions:
                    pos["moon_base"] = pos["last_value"]
                return
            if s["stop_loss_pct"] > 0 and change <= -s["stop_loss_pct"]:
                await self.close(mint, f"🛑 Stop-Loss ({change:+.0f} %)")
                return
            held_min = (time.time() - pos["opened"]) / 60
            if s["time_stop_min"] > 0 and held_min >= s["time_stop_min"]:
                await self.close(mint, f"⏱ Zeit-Stopp nach {held_min:.0f} min ({change:+.0f} %)")
                return
        elif pos["stage"] == 3 and pos.get("moon_base", 0) > 0 and s["tp4_sell_pct"] > 0:
            if pos["last_value"] >= pos["moon_base"] * s["tp4_moon_x"]:
                await self.partial_sell(mint, pos, s["tp4_sell_pct"], 4, f"🌙 Moonbag hat {s['tp4_moon_x']:g}x gemacht")

    async def partial_sell(self, mint: str, pos: dict, pct: float, new_stage: int, reason: str):
        st = self.state
        pct = min(max(pct, 0), 100)
        if pct >= 100:
            await self.close(mint, reason)
            return
        sell_tokens = pos["tokens"] * pct / 100
        proceeds = self.value_of(pos, sell_tokens)
        pos["tokens"] -= sell_tokens
        pos["taken_sol"] += proceeds
        pos["stage"] = new_stage
        pos["last_value"] = self.value_of(pos, pos["tokens"])
        st.balance_sol += proceeds
        st.history.append({"kind": "teil", "symbol": pos["symbol"], "mint": mint, "stage": new_stage,
                           "amount_sol": proceeds, "closed": time.time()})
        self.dirty = True
        gain = pos["taken_sol"] - pos["cost_sol"]
        if new_stage == 3:
            extra = (f"🌙 Rest ({100 - pct:g} %) bleibt als Moonbag. Bei {self.s['tp4_moon_x']:g}x "
                     f"verkaufe ich {self.s['tp4_sell_pct']:g} % davon.")
        else:
            extra = "🖐 Der Rest bleibt unberührt – den verkaufst du selbst (/verkaufen SYMBOL)."
        self.notify(
            f"💰 <b>TEST-VERKAUF {pct:g} % – {html.escape(pos['symbol'])}</b>\n{html.escape(reason)}\n"
            f"Erlös {proceeds:.4f} SOL · bisher gesichert {gain:+.4f} SOL\n{extra}\n"
            f"Testguthaben: {st.balance_sol:.4f} SOL"
        )

    async def close(self, mint: str, reason: str):
        st = self.state
        pos = st.positions.pop(mint, None)
        if not pos:
            return
        proceeds = self.value_of(pos, pos["tokens"]) if self.current_price(pos) > 0 else 0.0
        st.balance_sol += proceeds
        total = pos["taken_sol"] + proceeds
        pnl = total - pos["cost_sol"]
        pnl_pct = (total / pos["cost_sol"] - 1) * 100
        st.history.append({"kind": "zu", "symbol": pos["symbol"], "mint": mint, "pnl_sol": pnl,
                           "pnl_pct": pnl_pct, "stage": pos["stage"], "reason": reason, "closed": time.time()})
        self.dirty = True
        await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})
        self.notify(
            f"{'✅' if pnl >= 0 else '❌'} <b>TEST: geschlossen – {html.escape(pos['symbol'])}</b>\n"
            f"{html.escape(reason)}\nErgebnis: {pnl_pct:+.1f} % ({pnl:+.4f} SOL)\n"
            f"Testguthaben: {st.balance_sol:.4f} SOL"
        )

    async def manual_sell(self, query: str) -> str:
        q = query.strip().lower()
        match = [m for m, p in self.state.positions.items() if m.lower() == q or p["symbol"].lower() == q]
        if not match:
            return "Keine offene Position mit diesem Namen."
        await self.close(match[0], "✋ Manuell verkauft")
        self.state.save()
        return "Erledigt."

    # ---------- Regelmäßige Aufgaben (jede Sekunde)
    async def housekeeping(self):
        now = time.time()
        await self.refresh_sol_price()
        # abgelaufene Kandidaten
        for mint, c in list(self.watch.items()):
            if now - c["created"] > self.s["max_age_s"]:
                await self.drop(mint, c.get("why", "?"), final=False)
        # Positionen: Zeit-Stopp + Kurs über DEX Screener wenn PumpPortal schweigt (z. B. nach Migration)
        stale = [m for m, p in self.state.positions.items() if now - p.get("last_event", 0) > STALE_SECONDS]
        if stale and now - self.last_dex_poll > 10:
            self.last_dex_poll = now
            await self.poll_dex(stale)
        for mint, pos in list(self.state.positions.items()):
            if pos["stage"] == 0:
                await self.check_position(mint, pos)
        await self.daily_report()
        if self.dirty and now - self.last_save > 5:
            self.state.save()
            self.last_save, self.dirty = now, False

    async def poll_dex(self, mints: list[str]):
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            try:
                r = await self.client.get(f"{DEX}/tokens/v1/solana/{','.join(chunk)}", timeout=10)
                r.raise_for_status()
                pairs = r.json() or []
            except Exception as e:
                log.warning("DEX Screener: %s", e)
                continue
            best = {}
            for p in pairs:
                m = (p.get("baseToken") or {}).get("address")
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                if m in chunk and (m not in best or liq > best[m][0]):
                    best[m] = (liq, p)
            for m, (liq, p) in best.items():
                pos = self.state.positions.get(m)
                if not pos:
                    continue
                quote = (p.get("quoteToken") or {}).get("symbol", "")
                price = float(p.get("priceNative") or 0) if quote in ("SOL", "WSOL") else \
                    (float(p.get("priceUsd") or 0) / self.sol_usd if self.sol_usd else 0)
                if price > 0:
                    pos["src"], pos["dex_price"] = "dex", price
                    if liq < 500:
                        await self.close(m, "Liquidität weg (Rug) – Rest wertlos")
                        continue
                    await self.check_position(m, pos)

    async def daily_report(self):
        st = self.state
        now = datetime.now(TZ)
        today = now.strftime("%Y-%m-%d")
        if st.last_report == today or now.hour < int(self.s["daily_report_hour"]):
            return
        st.last_report = today
        self.dirty = True
        if not st.positions:
            return
        manual = [p for p in st.positions.values() if p["stage"] == 4]
        running = [p for p in st.positions.values() if p["stage"] < 4]
        lines = [f"☀️ <b>Täglicher Hinweis – {len(st.positions)} Trades laufen noch</b>"]
        if manual:
            lines.append("\n🖐 <b>Bitte manuell schließen</b> (Bot verkauft hier nichts mehr):")
            lines += [f"• {html.escape(p['symbol'])} – Rest ≈ {p['last_value']:.4f} SOL · "
                      f"<code>/verkaufen {html.escape(p['symbol'])}</code>" for p in manual]
        if running:
            lines.append("\n▶️ <b>Laufen automatisch weiter:</b>")
            lines += [f"• {html.escape(p['symbol'])} – {'Moonbag' if p['stage'] == 3 else 'aktiv'} · "
                      f"Rest ≈ {p['last_value']:.4f} SOL" for p in running]
        lines.append("\nOffene Trades schließt du jederzeit mit /verkaufen SYMBOL.")
        self.notify("\n".join(lines)[:4000])


# --------------------------------------------------------------------------- PumpPortal-Verbindung

async def pumpportal_loop(engine: Engine):
    delay = 5
    while True:
        if not ALLOWED_CHAT_ID:
            await asyncio.sleep(10)
            continue
        try:
            async with websockets.connect(PUMPPORTAL_WS, ping_interval=20, ping_timeout=20, max_size=2**20) as ws:
                engine.ws = ws
                engine.connected = True
                delay = 5
                await engine.send({"method": "subscribeNewToken"})
                keys = list(engine.state.positions) + list(engine.watch)
                if keys:
                    await engine.send({"method": "subscribeTokenTrade", "keys": keys})
                log.info("PumpPortal verbunden (%d Coins abonniert)", len(keys))
                async for raw in ws:
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        try:
                            await engine.on_message(data)
                        except Exception:
                            log.exception("Fehler bei Nachricht")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("PumpPortal getrennt: %s – neuer Versuch in %s s", e, delay)
        engine.ws = None
        engine.connected = False
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)


# --------------------------------------------------------------------------- Telegram

def authorized(update: Update) -> bool:
    return bool(ALLOWED_CHAT_ID) and str(update.effective_chat.id) == ALLOWED_CHAT_ID


def guard(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            if not ALLOWED_CHAT_ID:
                await update.message.reply_text(
                    f"Deine Chat-ID ist: {update.effective_chat.id}\n"
                    "Trag sie bei Railway als Variable TELEGRAM_CHAT_ID ein, dann startet der Bot.")
            return
        await fn(update, ctx)
    return wrapper


HELP = (
    "🚀 <b>Ultra-Sniper – TESTMODUS</b>\n"
    "Kauft ganz neue pump.fun-Coins (max. 2 min alt), nur zum Schein.\n\n"
    "/status – Guthaben, Verbindung, offene Positionen\n"
    "/positionen – offene Test-Positionen\n"
    "/verlauf – letzte Verkäufe\n"
    "/statistik – gefunden, gekauft, woran Coins scheitern\n"
    "/einstellungen – alle Regeln\n"
    "/set name wert – Regel ändern, z. B. <code>/set tp_price_pct 25</code>\n"
    "/verkaufen SYMBOL – Position manuell schließen\n"
    "/pause, /weiter – Käufe stoppen/starten\n"
    "/reset ja – Testkonto zurücksetzen"
)


def eng(ctx) -> Engine:
    return ctx.application.bot_data["engine"]


@guard
async def cmd_start(update, ctx):
    await update.message.reply_html(HELP)


@guard
async def cmd_status(update, ctx):
    e = eng(ctx)
    st = e.state
    active = [p for p in st.positions.values() if p["stage"] == 0]
    moon = [p for p in st.positions.values() if p["stage"] == 3]
    manual = [p for p in st.positions.values() if p["stage"] == 4]
    open_val = sum(p.get("last_value", 0) for p in st.positions.values())
    total = st.balance_sol + open_val
    start = float(st.settings["start_balance_sol"])
    closed = [h for h in st.history if h.get("kind") == "zu"]
    winners = {h["mint"] for h in st.history if h.get("kind") == "teil" and h.get("stage") == 3}
    losers = [h for h in closed if h.get("stage", 0) == 0 and h["pnl_sol"] < 0]
    decided = len(winners) + len(losers)
    rate = f"{len(winners) / decided * 100:.0f} %" if decided else "–"
    await update.message.reply_html(
        f"📊 <b>Status</b> {'⏸ pausiert' if st.paused else '▶️ läuft'} · "
        f"pump.fun {'🟢 verbunden' if e.connected else '🔴 getrennt'}\n"
        f"Freies Guthaben: {st.balance_sol:.4f} SOL\n"
        f"Offen: {len(active)} aktiv · {len(moon)} Moonbags · {len(manual)} manuell schließen\n"
        f"Wert offener Trades ≈ {open_val:.4f} SOL\n"
        f"Gesamt ≈ {total:.4f} SOL ({(total / start - 1) * 100:+.1f} % seit Start)\n"
        f"Gewinnmitnahmen: {len(winners)} · Verluste: {len(losers)} · Quote {rate}\n"
        f"Käufe heute: {st.buys_today()}/{st.settings['max_trades_per_day']} · "
        f"gerade beobachtet: {len(e.watch)} Coins"
    )


@guard
async def cmd_positions(update, ctx):
    st = eng(ctx).state
    if not st.positions:
        await update.message.reply_text("Keine offenen Test-Positionen.")
        return
    lines = []
    for p in sorted(st.positions.values(), key=lambda x: x["stage"])[-40:]:
        tag = {0: "•", 3: "🌙", 4: "🖐"}.get(p["stage"], "•")
        mins = (time.time() - p["opened"]) / 60
        lines.append(f"{tag} <a href=\"https://pump.fun/coin/{p['mint']}\">{html.escape(p['symbol'])}</a> "
                     f"Kurs {p.get('last_change', 0):+.0f} % · Rest ≈ {p['last_value']:.4f} SOL · "
                     f"gesichert {p['taken_sol']:.4f} · {mins:.0f} min")
    await update.message.reply_html("\n".join(lines), disable_web_page_preview=True)


@guard
async def cmd_history(update, ctx):
    st = eng(ctx).state
    if not st.history:
        await update.message.reply_text("Noch keine Verkäufe.")
        return
    lines = []
    for h in st.history[-15:]:
        if h.get("kind") == "teil":
            lines.append(f"💰 {html.escape(h['symbol'])} {'Gewinnmitnahme' if h['stage'] == 3 else 'Moonbag'}: "
                         f"{h['amount_sol']:.4f} SOL")
        else:
            lines.append(f"{'✅' if h['pnl_sol'] >= 0 else '❌'} {html.escape(h['symbol'])} "
                         f"{h['pnl_pct']:+.1f} % ({h['pnl_sol']:+.4f} SOL) – {html.escape(h['reason'])}")
    await update.message.reply_html("\n".join(lines))


def _top(d: dict, n: int = 8) -> list[str]:
    items = sorted(d.items(), key=lambda kv: -kv[1])
    lines = [f"  • {html.escape(k)}: {v}" for k, v in items[:n]]
    if len(items) > n:
        lines.append(f"  • weitere: {sum(v for _, v in items[n:])}")
    return lines or ["  –"]


@guard
async def cmd_stats(update, ctx):
    e = eng(ctx)
    st = e.state
    if ctx.args[:1] == ["reset"]:
        st.stats = new_stats()
        st.save()
        await update.message.reply_text("Statistik zurückgesetzt – zählt ab jetzt neu.")
        return
    S = st.stats
    hours = max((time.time() - S["since"]) / 3600, 1 / 60)
    since = datetime.fromtimestamp(S["since"], TZ).strftime("%d.%m. %H:%M")
    found, bought = S.get("found", 0), S.get("bought", 0)
    per_day = lambda x: f" · ≈ {x / hours * 24:.0f} pro Tag" if hours >= 1 else ""
    waiting = {}
    for c in e.watch.values():
        bump(waiting, c.get("why", "?"))
    lines = [
        f"📈 <b>Statistik seit {since}</b> ({hours:.1f} h)",
        f"Neue pump.fun-Coins: <b>{found}</b>{per_day(found)}",
        f"Gekauft: <b>{bought}</b>{per_day(bought)}" + ("" if hours >= 1 else " · Hochrechnung ab 1 h"),
        "",
        f"❌ <b>Sofort aussortiert: {sum(S.get('rejected', {}).values())}</b>",
        *_top(S.get("rejected", {})),
        "",
        f"⌛ <b>Nach 2 min abgelaufen: {sum(S.get('expired', {}).values())}</b> (letzter Grund)",
        *_top(S.get("expired", {})),
        "",
        f"👀 <b>Gerade beobachtet: {len(e.watch)}</b>",
        *_top(waiting),
        "",
        "Neu zählen: /statistik reset",
    ]
    await update.message.reply_html("\n".join(lines)[:4000])


@guard
async def cmd_settings(update, ctx):
    s = eng(ctx).state.settings
    lines = [f"{SETTING_LABELS[k]}: <b>{s[k]:g}</b>\n   <code>{k}</code>" for k in DEFAULT_SETTINGS]
    await update.message.reply_html("⚙️ <b>Einstellungen</b>\n" + "\n".join(lines))


@guard
async def cmd_set(update, ctx):
    e = eng(ctx)
    if len(ctx.args) != 2 or ctx.args[0] not in DEFAULT_SETTINGS:
        await update.message.reply_text("So geht's: /set name wert\nNamen siehst du unter /einstellungen.")
        return
    key, raw = ctx.args
    try:
        val = float(raw.replace(",", "."))
        if isinstance(DEFAULT_SETTINGS[key], int):
            val = int(val)
        if val < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Bitte eine positive Zahl angeben.")
        return
    e.state.settings[key] = val
    e.state.save()
    note = " (gilt nach /reset ja)" if key == "start_balance_sol" else ""
    await update.message.reply_text(f"{SETTING_LABELS[key]} = {val:g}{note}")


@guard
async def cmd_sell(update, ctx):
    if not ctx.args:
        await update.message.reply_text("So geht's: /verkaufen SYMBOL")
        return
    await update.message.reply_text(await eng(ctx).manual_sell(" ".join(ctx.args)))


@guard
async def cmd_pause(update, ctx):
    e = eng(ctx)
    e.state.paused = True
    e.state.save()
    await update.message.reply_text("⏸ Pausiert. Offene Positionen werden weiter überwacht.")


@guard
async def cmd_resume(update, ctx):
    e = eng(ctx)
    e.state.paused = False
    e.state.save()
    await update.message.reply_text("▶️ Käufe laufen wieder.")


@guard
async def cmd_reset(update, ctx):
    if ctx.args[:1] != ["ja"]:
        await update.message.reply_text("Löscht alle Test-Trades. Zum Bestätigen: /reset ja")
        return
    e = eng(ctx)
    e.state.reset()
    e.state.save()
    await update.message.reply_text(f"Testkonto zurückgesetzt: {e.state.balance_sol:g} SOL.")


async def housekeeping_job(ctx: ContextTypes.DEFAULT_TYPE):
    if not ALLOWED_CHAT_ID:
        return
    e = eng(ctx)
    try:
        await e.housekeeping()
    except Exception:
        log.exception("Fehler in housekeeping")


async def post_init(app: Application):
    client = httpx.AsyncClient(headers={"User-Agent": "ultrasniper-paper/1.0", "Accept": "application/json"})

    async def notify(text: str):
        if not ALLOWED_CHAT_ID:
            return
        try:
            await app.bot.send_message(ALLOWED_CHAT_ID, text, parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True)
        except Exception:
            log.exception("Telegram-Nachricht fehlgeschlagen")

    engine = Engine(State(STATE_FILE), client, notify)
    app.bot_data["client"] = client
    app.bot_data["engine"] = engine
    app.job_queue.run_repeating(housekeeping_job, interval=1, first=2)
    app.bot_data["ws_task"] = asyncio.create_task(pumpportal_loop(engine))
    if ALLOWED_CHAT_ID:
        await notify("🚀 Ultra-Sniper gestartet (TESTMODUS). /start zeigt alle Befehle.")
    else:
        log.warning("TELEGRAM_CHAT_ID fehlt – schreib dem Bot /start, um deine Chat-ID zu erfahren.")


async def post_shutdown(app: Application):
    task = app.bot_data.get("ws_task")
    if task:
        task.cancel()
    engine = app.bot_data.get("engine")
    if engine:
        engine.state.save()
    client = app.bot_data.get("client")
    if client:
        await client.aclose()


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN fehlt (Variable bei Railway eintragen).")
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for name, fn in [("start", cmd_start), ("hilfe", cmd_start), ("status", cmd_status),
                     ("positionen", cmd_positions), ("verlauf", cmd_history), ("statistik", cmd_stats),
                     ("einstellungen", cmd_settings), ("set", cmd_set), ("verkaufen", cmd_sell),
                     ("pause", cmd_pause), ("weiter", cmd_resume), ("reset", cmd_reset)]:
        app.add_handler(CommandHandler(name, fn))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
