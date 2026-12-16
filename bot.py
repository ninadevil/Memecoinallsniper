"""
Ultra-Sniper – TESTMODUS oder LIVE

LIVE=1 (Railway-Variable)  -> echte Trades über PumpPortal Lightning (eigene Trading-Wallet)
sonst                      -> Testmodus (Paper Trading) mit realistischen Kosten und Verzögerung

Liest jeden neuen pump.fun-Coin und jeden Kauf/Verkauf live über PumpPortal mit.
Holder, größter Holder, Liquidität und Kurs werden selbst aus den Trades berechnet.

Regeln (alle per /set änderbar):
- Coin höchstens 2 Minuten alt, Liquidität mind. 1.000 $, max. 15 Holder, größter Holder max. 30 %
- nicht kaufen, wenn der Entwickler schon verkauft hat; jeden Coin nur einmal
- Gewinnmitnahme / Stop-Loss werden am ECHTEN Verkaufswert nach allen Kosten gemessen
- +18 % -> 90 % verkaufen, Rest = Moonbag; Moonbag 5x -> 90 % davon verkaufen, Rest manuell
- Stop-Loss -10 %, Zeit-Stopp nach 5 Minuten (beides nur vor der Gewinnmitnahme)
- Not-Aus: /stopp (pausiert und verkauft alles)
- Tagesverlust-Grenze: bei Erreichen wird automatisch pausiert

Der Bot kennt KEINEN Private Key. Er nutzt nur den PumpPortal-API-Key der Lightning-Wallet
und deren öffentliche Adresse.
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
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("websockets").setLevel(logging.WARNING)
log = logging.getLogger("ultrasniper")

TZ = ZoneInfo("Europe/Berlin")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))

LIVE = os.getenv("LIVE", "0").strip() == "1"
API_KEY = os.getenv("PUMPPORTAL_API_KEY", "").strip()
WALLET = os.getenv("WALLET_ADDRESS", "").strip().strip('"').strip("'").strip()

B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def valid_pubkey(x: str) -> bool:
    """Grobe Prüfung einer Solana-Adresse (Base58, 32–44 Zeichen)."""
    return 32 <= len(x) <= 44 and set(x) <= B58
RPC_URL = os.getenv("RPC_URL", "").strip() or "https://api.mainnet-beta.solana.com"

# Test und Live haben getrennte Dateien – Test-Positionen werden nie echt verkauft.
STATE_FILE = DATA_DIR / ("state_live.json" if LIVE else "state.json")
TRADES_FILE = DATA_DIR / ("trades_live.jsonl" if LIVE else "trades.jsonl")   # Lern-Daten
SHADOW_S = 15 * 60          # Kurs nach dem Verkauf weiter beobachten bis 15 min nach dem Kauf
LEARN_MIN_TRADES = 100      # vorher keine Vorschläge

PUMPPORTAL_WS = "wss://pumpportal.fun/api/data"
TRADE_URL = "https://pumpportal.fun/api/trade"
DEX = "https://api.dexscreener.com"
SOL_MINT = "So11111111111111111111111111111111111111112"

PUMP_TOTAL_SUPPLY = 1_000_000_000
VIRTUAL_SOL_START = 30.0
STALE_SECONDS = 60
TX_TIMEOUT_S = 75              # so lange auf Bestätigung einer Transaktion warten
DATA_COST_PER_10K = 0.01       # PumpPortal: 0,01 SOL pro 10.000 Nachrichten (Trade-Streams)

SETTINGS_VERSION = 1
DEFAULT_SETTINGS = {
    # Konto / Risiko
    "trade_size_sol": 0.2,
    "start_balance_sol": 10.0,
    "max_open_positions": 50,
    "max_trades_per_day": 20,
    "max_daily_loss_sol": 1.0,
    "reserve_sol": 0.05,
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
    # Ausführung
    "priority_fee_sol": 0.0005,
    "api_slippage_pct": 15.0,
    # Kosten-Schätzung (Test: wird abgezogen; Live: nur für die Wert-Anzeige)
    "fee_pct": 1.0,
    "slippage_pct": 1.0,
    "sim_delay_s": 2.0,
    # Täglicher Hinweis
    "daily_report_hour": 9,
    # Selbstlernen (schlägt nur vor – ändert nie ohne dein Ja)
    "learn_on": 1,
    "learn_every": 100,
    "learn_window": 300,
}
LIVE_START_OVERRIDES = {"trade_size_sol": 0.05, "max_daily_loss_sol": 0.3, "max_open_positions": 5,
                        "max_trades_per_day": 20}

SETTING_LABELS = {
    "trade_size_sol": "Einsatz pro Kauf (SOL)",
    "start_balance_sol": "Startguthaben Test (SOL)",
    "max_open_positions": "Max. aktive Positionen (ohne Moonbags)",
    "max_trades_per_day": "Max. Käufe pro Tag",
    "max_daily_loss_sol": "Max. Tagesverlust (SOL), dann Pause (0 = aus)",
    "reserve_sol": "Reserve, die nie eingesetzt wird (SOL)",
    "max_age_s": "Coin max. Alter (Sekunden)",
    "min_liquidity_usd": "Min. Liquidität ($, echtes SOL in der Curve)",
    "max_holders": "Max. Anzahl Holder",
    "min_holders": "Min. Anzahl Holder",
    "max_top_holder_pct": "Größter Holder max. (%)",
    "block_dev_sold": "Nicht kaufen wenn Entwickler verkauft hat (1/0)",
    "tp_price_pct": "Gewinnmitnahme ab Plus nach Kosten (%)",
    "tp_sell_pct": "Gewinnmitnahme: verkaufen (%)",
    "tp4_moon_x": "Moonbag-Verkauf bei (x)",
    "tp4_sell_pct": "Moonbag-Verkauf: davon (%)",
    "stop_loss_pct": "Stop-Loss nach Kosten (%, 0 = aus)",
    "time_stop_min": "Zeit-Stopp (min, 0 = aus)",
    "priority_fee_sol": "Priority Fee pro Transaktion (SOL)",
    "api_slippage_pct": "Erlaubter Slippage bei echten Trades (%)",
    "fee_pct": "Gebühr pro Trade (%) – Lightning = 1",
    "slippage_pct": "Geschätzter Slippage (%)",
    "sim_delay_s": "Test: Verzögerung bis Ausführung (s)",
    "daily_report_hour": "Täglicher Hinweis um (Uhr)",
    "learn_on": "Selbstlernen: Vorschläge senden (1/0)",
    "learn_every": "Selbstlernen: Auswertung alle X neuen Trades",
    "learn_window": "Selbstlernen: ausgewertet werden die letzten X Trades",
}


class TradeError(Exception):
    pass


def bump(d: dict, key: str, n: int = 1):
    d[key] = d.get(key, 0) + n


def new_stats() -> dict:
    return {"since": time.time(), "found": 0, "bought": 0, "failed": 0, "msgs": 0,
            "rejected": {}, "expired": {}}


def today_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- Bonding-Curve-Mathe

def spot_price(v_sol: float, v_tokens: float) -> float:
    return v_sol / v_tokens if v_tokens else 0.0


def curve_buy(v_sol: float, v_tokens: float, sol_in: float) -> float:
    if v_sol <= 0 or v_tokens <= 0:
        return 0.0
    return v_tokens - (v_sol * v_tokens) / (v_sol + sol_in)


def curve_sell(v_sol: float, v_tokens: float, tokens_in: float) -> float:
    if v_sol <= 0 or v_tokens <= 0:
        return 0.0
    return v_sol - (v_sol * v_tokens) / (v_tokens + tokens_in)


# --------------------------------------------------------------------------- Selbstlernen
#
# Jeder Trade wird mit seinen Kaufdaten und dem Kursverlauf gespeichert (Wert der GANZEN Position
# nach allen Kosten, als Plus/Minus in Bruchteilen, z. B. 0.18 = +18 %). Nach dem Verkauf läuft die
# Beobachtung bis 15 min nach dem Kauf weiter, damit man sieht, was andere Regeln gebracht hätten.
# Die Auswertung spielt dann andere Verkaufsregeln und strengere Kauf-Filter auf denselben Trades
# durch und schlägt eine Änderung nur vor, wenn sie in BEIDEN Hälften der Daten besser war.

EXIT_GRID = {
    "tp_price_pct": [8, 10, 12, 15, 18, 22, 26, 30, 40, 50],
    "tp_sell_pct": [50, 70, 80, 90, 100],
    "stop_loss_pct": [5, 8, 10, 12, 15, 20, 25],      # Stop-Loss bleibt immer an
    "time_stop_min": [1, 2, 3, 5, 7, 10, 14],
}
MAX_STEPS = 2      # pro Vorschlag ändert sich jeder Wert höchstens um 2 Stufen


def nearby(grid: list, current) -> list:
    """Nur Werte in der Nähe des aktuellen Werts (keine großen Sprünge)."""
    g = sorted(set(grid))
    i = min(range(len(g)), key=lambda j: abs(g[j] - current))
    return sorted(set(g[max(i - MAX_STEPS, 0):i + MAX_STEPS + 1]) | {current})


FILTER_STEPS = {   # nur strenger machen – übersprungene Coins kennt der Bot nicht
    "min_liquidity_usd": ("min", [1.25, 1.5, 2.0]),
    "max_holders": ("max", [-2, -4]),
    "min_holders": ("min_abs", [1, 2]),
    "max_top_holder_pct": ("max", [-5, -10]),
    "max_age_s": ("max", [-30, -60]),
}
FEAT_KEY = {"min_liquidity_usd": "liq", "max_holders": "holders", "min_holders": "holders",
            "max_top_holder_pct": "top", "max_age_s": "age"}


def sim_trade(path: list, p: dict) -> float:
    """Ergebnis (Bruchteil) eines Trades mit den Verkaufsregeln p, nachgespielt auf seinem Kursverlauf."""
    if not path:
        return 0.0
    tp, sell = p["tp_price_pct"] / 100, p["tp_sell_pct"] / 100
    sl, T = p["stop_loss_pct"] / 100, p["time_stop_min"] * 60
    mx, ms = p["tp4_moon_x"], p["tp4_sell_pct"] / 100
    realized, rem, stage, base, prev = 0.0, 1.0, 0, 0.0, None
    for t, c in path:
        v = 1 + c
        if stage == 0:
            if T > 0 and t >= T:
                return realized + rem * (1 + (prev if prev is not None else c)) - 1
            if c >= tp:
                realized += sell * v
                rem = 1 - sell
                if rem <= 1e-9:
                    return realized - 1
                stage, base = 3, rem * v
            elif sl > 0 and c <= -sl:
                return realized + rem * v - 1
        elif stage == 3 and ms > 0 and rem * v >= base * mx:
            realized += rem * ms * v
            rem *= 1 - ms
            stage = 4
        prev = c
    return realized + rem * (1 + path[-1][1]) - 1


def _mean(x):
    return sum(x) / len(x) if x else 0.0


def analyze(trades: list, settings: dict) -> dict:
    """Sucht bessere Verkaufsregeln und einen strengeren Kauf-Filter. Läuft in einem eigenen Thread."""
    n = len(trades)
    paths = [t["path"] for t in trades]
    half = n // 2
    cur = {k: settings[k] for k in (*EXIT_GRID, "tp4_moon_x", "tp4_sell_pct")}

    def results(p):
        return [sim_trade(pa, p) for pa in paths]

    base = results(cur)
    best = dict(cur)
    for _ in range(2):   # zwei Runden: jeden Regler einzeln optimieren
        for k, grid in EXIT_GRID.items():
            if cur[k] == 0 and k == "stop_loss_pct":
                continue          # vom Nutzer bewusst ausgeschaltet – nicht anfassen
            scores = {v: _mean(results({**best, k: v})) for v in nearby(grid, cur[k])}
            top = max(scores.values())
            best[k] = best[k] if scores[best[k]] >= top - 1e-9 else max(scores, key=scores.get)
    new = results(best)
    exit_ok = (_mean(new) - _mean(base) >= 0.01 and _mean(new[:half]) >= _mean(base[:half])
               and _mean(new[half:]) >= _mean(base[half:]))
    if not exit_ok:
        best, new = dict(cur), base
    changes = {k: (cur[k], best[k]) for k in EXIT_GRID if best[k] != cur[k]}

    # Kauf-Filter: welcher eine strengere Wert hätte am meisten gebracht?
    filt, filt_gain, keep_mask = None, 0.0, [True] * n
    for key, (kind, steps) in FILTER_STEPS.items():
        now = settings[key]
        for st in steps:
            if kind == "min":
                val = round(now * st) if now else None
            elif kind == "min_abs":
                val = now + st
            else:
                val = now + st
            if val is None or val <= 0:
                continue
            fk = FEAT_KEY[key]
            keep = [(t["feat"].get(fk, 0) >= val) if kind.startswith("min") else (t["feat"].get(fk, 0) <= val)
                    for t in trades]
            if sum(keep) < 0.6 * n:
                continue
            gain = sum(r for r, k in zip(new, keep) if k) - sum(new)
            g1 = sum(r for r, k in zip(new[:half], keep[:half]) if k) - sum(new[:half])
            g2 = sum(r for r, k in zip(new[half:], keep[half:]) if k) - sum(new[half:])
            if gain > filt_gain and g1 > 0 and g2 > 0 and gain / n >= 0.005:
                filt, filt_gain, keep_mask = (key, now, val), gain, keep
    if filt:
        changes[filt[0]] = (filt[1], filt[2])
    final = [r if k else 0.0 for r, k in zip(new, keep_mask)]
    return {
        "n": n, "changes": changes,
        "cur_avg": _mean(base), "cur_sum": sum(base), "cur_win": sum(1 for r in base if r > 0) / n,
        "new_avg": _mean(final), "new_sum": sum(final), "new_win": sum(1 for r in final if r > 0) / max(sum(keep_mask), 1),
        "skipped": n - sum(keep_mask),
    }


def load_trades(limit: int) -> list:
    if not TRADES_FILE.exists():
        return []
    lines = TRADES_FILE.read_text().splitlines()[-limit:]
    out = []
    for ln in lines:
        try:
            t = json.loads(ln)
            if t.get("path"):
                out.append(t)
        except ValueError:
            pass
    return out


# --------------------------------------------------------------------------- Zustand

class State:
    def __init__(self, path: Path):
        self.path = path
        self.fresh = not path.exists()
        self.settings = dict(DEFAULT_SETTINGS)
        self.paused = False
        self.balance_sol = None
        self.positions = {}
        self.history = []
        self.day = {"date": "", "buys": 0, "pnl": 0.0}
        self.bought = {}
        self.last_report = ""
        self.stats = new_stats()
        self.shadow = {}
        self.proposal = None
        self.learn_new = 0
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
                self.day = {"date": "", "buys": 0, "pnl": 0.0, **data.get("day", {})}
                self.bought = data.get("bought", {})
                self.last_report = data.get("last_report", "")
                self.stats = {**new_stats(), **(data.get("stats") or {})}
                self.shadow = data.get("shadow", {})
                self.proposal = data.get("proposal")
                self.learn_new = data.get("learn_new", 0)
            except Exception:
                log.exception("Zustand konnte nicht geladen werden – starte neu")
        if self.balance_sol is None:
            self.balance_sol = 0.0 if LIVE else float(self.settings["start_balance_sol"])

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 30 * 86400
        self.bought = {m: t for m, t in self.bought.items() if t > cutoff}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "settings_version": SETTINGS_VERSION, "settings": self.settings, "paused": self.paused,
            "balance_sol": self.balance_sol, "positions": self.positions, "history": self.history[-500:],
            "day": self.day, "bought": self.bought, "last_report": self.last_report, "stats": self.stats,
            "shadow": self.shadow, "proposal": self.proposal, "learn_new": self.learn_new,
        }))
        tmp.replace(self.path)

    def roll_day(self):
        if self.day.get("date") != today_str():
            self.day = {"date": today_str(), "buys": 0, "pnl": 0.0}

    def buys_today(self) -> int:
        self.roll_day()
        return self.day["buys"]

    def pnl_today(self) -> float:
        self.roll_day()
        return self.day.get("pnl", 0.0)

    def reset(self):
        if not LIVE:
            self.balance_sol = float(self.settings["start_balance_sol"])
        self.positions, self.history, self.bought = {}, [], {}
        self.day = {"date": "", "buys": 0, "pnl": 0.0}
        self.stats = new_stats()


# --------------------------------------------------------------------------- Engine

class Engine:
    def __init__(self, state: State, client, notify):
        self.state = state
        self.client = client
        self.notify_fn = notify
        self.watch = {}
        self.ws = None
        self.ws_lock = asyncio.Lock()
        self.connected = False
        self.sol_usd = 0.0
        self.sol_ts = 0.0
        self.last_save = 0.0
        self.last_dex_poll = 0.0
        self.last_wallet = 0.0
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

    def notify(self, text: str, mint: str | None = None):
        """Nachricht an Telegram; mit `mint` bekommt sie einen Verkaufs-Knopf."""
        self.spawn(self.notify_fn(text, sell_kb([(mint, "💰 Jetzt verkaufen")]) if mint else None))

    @property
    def tag(self) -> str:
        return "LIVE" if LIVE else "TEST"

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

    # ---------- Solana-RPC (nur lesen)
    async def rpc(self, method: str, params: list):
        """Solana-RPC mit Wiederholung bei Überlastung (429) oder Serverfehlern."""
        last = ""
        for attempt in range(5):
            try:
                r = await self.client.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                          "params": params}, timeout=15)
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"Solana-RPC überlastet ({r.status_code})"
                else:
                    r.raise_for_status()
                    data = r.json()
                    if data.get("error"):
                        raise TradeError(f"RPC {method}: {data['error']}")
                    return data.get("result")
            except httpx.HTTPError as e:
                last = f"Solana-RPC nicht erreichbar: {e}"
            await asyncio.sleep(1.5 * (attempt + 1))
        raise TradeError(last + " – eigenen RPC (RPC_URL) eintragen")

    async def wallet_sol(self) -> float:
        res = await self.rpc("getBalance", [WALLET, {"commitment": "confirmed"}])
        return (res or {}).get("value", 0) / 1e9

    async def token_balance(self, mint: str) -> float:
        res = await self.rpc("getTokenAccountsByOwner",
                             [WALLET, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = 0.0
        for acc in (res or {}).get("value", []):
            amt = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(amt.get("uiAmountString") or 0)
        return total

    async def wallet_tokens(self) -> dict:
        """Alle Token in der Trading-Wallet (normales Token-Programm und Token-2022)."""
        out = {}
        for program in ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"):
            res = await self.rpc("getTokenAccountsByOwner",
                                 [WALLET, {"programId": program}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for acc in (res or {}).get("value", []):
                info = acc["account"]["data"]["parsed"]["info"]
                amt = float(info["tokenAmount"].get("uiAmountString") or 0)
                if amt > 0:
                    out[info["mint"]] = out.get(info["mint"], 0.0) + amt
        return out

    async def dex_info(self, mints: list[str]) -> dict:
        """Symbol und Preis in SOL pro Token von DEX Screener."""
        info = {}
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            try:
                r = await self.client.get(f"{DEX}/tokens/v1/solana/{','.join(chunk)}", timeout=10)
                r.raise_for_status()
                pairs = r.json() or []
            except Exception as e:
                log.warning("DEX Screener: %s", e)
                continue
            for p in pairs:
                m = (p.get("baseToken") or {}).get("address")
                if m not in chunk:
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                if m in info and info[m]["liq"] >= liq:
                    continue
                quote = (p.get("quoteToken") or {}).get("symbol", "")
                price = float(p.get("priceNative") or 0) if quote in ("SOL", "WSOL") else \
                    (float(p.get("priceUsd") or 0) / self.sol_usd if self.sol_usd else 0)
                info[m] = {"symbol": (p.get("baseToken") or {}).get("symbol", "?"), "price": price, "liq": liq}
        return info

    async def orphans(self) -> list[dict]:
        """Token in der Wallet, die der Bot NICHT als Position führt."""
        held = await self.wallet_tokens()
        unmanaged = [m for m in held if m not in self.state.positions]
        info = await self.dex_info(unmanaged) if unmanaged else {}
        rows = []
        for m in unmanaged:
            i = info.get(m, {})
            rows.append({"mint": m, "amount": held[m], "symbol": i.get("symbol", "?"),
                         "value": held[m] * i.get("price", 0.0)})
        return sorted(rows, key=lambda r: -r["value"])

    async def sell_orphan(self, mint: str, label: str):
        """Fremde/vergessene Token komplett verkaufen (ohne Buchführung als Position)."""
        try:
            res = await self.live_trade("sell", mint, "100%", False, "auto")
        except Exception as e:
            self.notify(f"⚠️ <b>Verkauf fehlgeschlagen – {html.escape(label)}</b>\n{html.escape(str(e))}")
            return
        await self.refresh_wallet(force=True)
        self.notify(f"🧹 <b>Vergessene Token verkauft – {html.escape(label)}</b>\n"
                    f"Erlös {res['sol']:+.4f} SOL · <a href=\"https://solscan.io/tx/{res['sig']}\">Transaktion</a>\n"
                    f"Guthaben: {self.state.balance_sol:.4f} SOL")

    async def refresh_wallet(self, force: bool = False):
        if not LIVE or (not force and time.time() - self.last_wallet < 15):
            return
        self.last_wallet = time.time()
        try:
            self.state.balance_sol = await self.wallet_sol()
            self.dirty = True
        except Exception as e:
            log.warning("Wallet-Guthaben: %s", e)

    async def wait_tx(self, sig: str) -> dict:
        deadline = time.time() + TX_TIMEOUT_S
        while time.time() < deadline:
            await asyncio.sleep(2)
            try:
                res = await self.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])
            except Exception as e:
                log.warning("Status %s: %s", sig[:8], e)
                continue
            st = ((res or {}).get("value") or [None])[0]
            if not st:
                continue
            if st.get("err"):
                raise TradeError("Transaktion auf der Chain fehlgeschlagen (z. B. Slippage)")
            if st.get("confirmationStatus") in ("confirmed", "finalized"):
                for _ in range(10):
                    try:
                        tx = await self.rpc("getTransaction", [sig, {"encoding": "jsonParsed",
                                                                     "commitment": "confirmed",
                                                                     "maxSupportedTransactionVersion": 0}])
                    except TradeError as e:
                        log.warning("Transaktion %s: %s", sig[:8], e)
                        tx = None
                    if tx:
                        return tx
                    await asyncio.sleep(2)
                raise TradeError("Transaktion bestätigt, aber Details nicht abrufbar")
        raise TradeError("keine Bestätigung innerhalb von 75 s")

    @staticmethod
    def tx_deltas(tx: dict, mint: str) -> tuple[float, float]:
        """Änderung von SOL und Token in der eigenen Wallet durch diese Transaktion."""
        meta = tx.get("meta") or {}
        keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
        sol = 0.0
        if WALLET in keys:
            i = keys.index(WALLET)
            sol = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9

        def tok(lst):
            return sum(float(b["uiTokenAmount"].get("uiAmountString") or 0) for b in lst or []
                       if b.get("owner") == WALLET and b.get("mint") == mint)
        return sol, tok(meta.get("postTokenBalances")) - tok(meta.get("preTokenBalances"))

    async def live_trade(self, action: str, mint: str, amount, in_sol: bool, pool: str) -> dict:
        body = {"action": action, "mint": mint, "amount": amount, "denominatedInSol": "true" if in_sol else "false",
                "slippage": self.s["api_slippage_pct"], "priorityFee": self.s["priority_fee_sol"], "pool": pool}
        try:
            r = await self.client.post(TRADE_URL, params={"api-key": API_KEY}, json=body, timeout=20)
            data = r.json()
        except Exception as e:
            raise TradeError(f"PumpPortal nicht erreichbar: {e}")
        sig = data.get("signature") if isinstance(data, dict) else None
        if not sig:
            err = data.get("errors") if isinstance(data, dict) else data
            raise TradeError(f"PumpPortal: {str(err)[:200]}")
        tx = await self.wait_tx(sig)
        sol, tokens = self.tx_deltas(tx, mint)
        return {"sig": sig, "sol": sol, "tokens": tokens}

    # ---------- Limits
    def can_buy(self) -> str | None:
        s, st = self.s, self.state
        if st.paused:
            return "pausiert"
        if s["max_daily_loss_sol"] > 0 and st.pnl_today() <= -s["max_daily_loss_sol"]:
            return "Tagesverlust erreicht"
        active = sum(1 for p in st.positions.values() if p.get("stage", 0) == 0)
        if active >= s["max_open_positions"]:
            return "max. Positionen erreicht"
        if st.buys_today() >= s["max_trades_per_day"]:
            return "Tageslimit erreicht"
        need = s["trade_size_sol"] + 2 * s["priority_fee_sol"]
        if st.balance_sol - (s["reserve_sol"] if LIVE else 0) < need:
            return "Guthaben zu niedrig"
        return None

    # ---------- Ereignisse von PumpPortal
    async def on_message(self, data: dict):
        mint = data.get("mint")
        if not mint:
            return
        self.state.stats["msgs"] = self.state.stats.get("msgs", 0) + 1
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
                if pos.get("status") == "open":
                    self.record(pos)
            await self.check_position(mint, pos)
            return
        sh = self.state.shadow.get(mint)
        if sh:
            if v_sol and v_tok:
                sh["v_sol"], sh["v_tokens"], sh["src"] = v_sol, v_tok, "curve"
                self.record(sh)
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
        s = self.s
        mint = c["mint"]
        age = time.time() - c["created"]
        if age > s["max_age_s"]:
            return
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
        feat = {"age": round(age, 1), "holders": n_holders, "top": round(top_pct, 2), "liq": round(liq),
                "buys": c["buys"], "sells": c["sells"]}
        self.start_buy(c, f"Alter {age:.0f} s · {n_holders} Holder · größter {top_pct:.0f} % · Liq ${liq:,.0f}", feat)

    async def drop(self, mint: str, reason: str, final: bool):
        c = self.watch.pop(mint, None)
        if not c:
            return
        bump(self.state.stats["rejected" if final else "expired"], reason)
        self.dirty = True
        if mint not in self.state.positions and mint not in self.state.shadow:
            await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})

    # ---------- Kauf
    def start_buy(self, c: dict, info: str, feat: dict | None = None):
        s, st = self.s, self.state
        size = float(s["trade_size_sol"])
        st.bought[c["mint"]] = time.time()
        st.roll_day()
        st.day["buys"] += 1
        st.stats["bought"] = st.stats.get("bought", 0) + 1
        if not LIVE:
            st.balance_sol -= size
        st.positions[c["mint"]] = {
            "mint": c["mint"], "symbol": c["symbol"], "name": c["name"], "creator": c["creator"],
            "status": "buying", "busy": True, "fails": 0, "retry_at": 0.0,
            "entry_price": 0.0, "tokens": 0.0, "cost_sol": size, "opened": time.time(),
            "stage": 0, "taken_sol": 0.0, "v_sol": c["v_sol"], "v_tokens": c["v_tokens"],
            "src": "curve", "last_event": time.time(), "dex_price": 0.0,
            "last_value": 0.0, "last_change": 0.0, "peak_change": 0.0, "moon_base": 0.0,
            "feat": feat or {}, "path": [],
        }
        self.dirty = True
        self.spawn(self.exec_buy(c["mint"], size, info))

    async def exec_buy(self, mint: str, size: float, info: str):
        st, s = self.state, self.s
        pos = st.positions.get(mint)
        if not pos:
            return
        sig = ""
        try:
            if LIVE:
                try:
                    res = await self.live_trade("buy", mint, size, True, "pump")
                    tokens, cost, sig = res["tokens"], -res["sol"], res["sig"]
                except TradeError as first:
                    # Vielleicht ist der Kauf doch durchgegangen – auf der Chain nachsehen.
                    try:
                        held = await self.token_balance(mint)
                    except Exception:
                        # Nicht prüfbar: Position NICHT vergessen, später erneut nachsehen.
                        pos.update(status="unclear", busy=False, checks=0, check_at=time.time() + 15)
                        self.dirty = True
                        self.notify(f"❓ <b>LIVE-Kauf unklar – {html.escape(pos['symbol'])}</b>\n"
                                    f"{html.escape(str(first))}\nIch prüfe gleich in der Wallet, ob er "
                                    "durchgegangen ist, und melde mich.")
                        return
                    if held <= 0:
                        raise
                    tokens, cost = held, size
            else:
                await asyncio.sleep(s["sim_delay_s"])
                sol_in = size * (1 - s["fee_pct"] / 100)
                tokens = curve_buy(pos["v_sol"], pos["v_tokens"], sol_in) * (1 - s["slippage_pct"] / 100)
                cost = size + s["priority_fee_sol"]
                st.balance_sol -= s["priority_fee_sol"]
            if tokens <= 0:
                raise TradeError("keine Token erhalten")
        except Exception as e:
            st.positions.pop(mint, None)
            st.stats["failed"] = st.stats.get("failed", 0) + 1
            if not LIVE:
                st.balance_sol += size
            self.dirty = True
            await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})
            await self.refresh_wallet(force=True)
            self.notify(f"⚠️ <b>{self.tag}-Kauf fehlgeschlagen – {html.escape(pos['symbol'])}</b>\n"
                        f"{html.escape(str(e))}")
            return
        pos.update(tokens=tokens, cost_sol=cost, entry_price=cost / tokens, status="open", busy=False,
                   tokens0=tokens, opened=time.time())
        self.record(pos)
        pos["last_value"] = self.value_of(pos, tokens)
        pos["last_change"] = (pos["last_value"] / cost - 1) * 100 if cost else 0.0
        self.dirty = True
        await self.refresh_wallet(force=True)
        tx = f' · <a href="https://solscan.io/tx/{sig}">Transaktion</a>' if sig else ""
        self.notify(
            f"🟢 <b>{self.tag}-KAUF {html.escape(pos['symbol'])}</b> – {html.escape(pos['name'])}\n"
            f"{info}\nBezahlt {cost:.4f} SOL inkl. Gebühren · Wert sofort ≈ {pos['last_value']:.4f} SOL "
            f"({pos['last_change']:+.1f} %)\n"
            f"<a href=\"https://pump.fun/coin/{mint}\">pump.fun</a> · "
            f"<a href=\"https://dexscreener.com/solana/{mint}\">DEX Screener</a>{tx}",
            mint
        )

    # ---------- Lern-Daten
    def record(self, rec: dict):
        """Einen Punkt des Kursverlaufs speichern: Wert der ursprünglichen Position nach Kosten."""
        tok, cost = rec.get("tokens0", 0), rec.get("cost_sol", 0)
        if tok <= 0 or cost <= 0 or self.current_price(rec) <= 0:
            return
        t = time.time() - rec["opened"]
        if t > SHADOW_S + 30:
            return
        c = self.value_of(rec, tok) / cost - 1
        path = rec.setdefault("path", [])
        if path and (len(path) >= 400 or (t - path[-1][0] < 2 and abs(c - path[-1][1]) < 0.02)):
            return
        path.append([round(t, 1), round(c, 4)])

    def finalize_trade(self, rec: dict):
        """Trade mit vollständigem Verlauf in die Lern-Datei schreiben."""
        if not rec.get("path"):
            return
        TRADES_FILE.parent.mkdir(parents=True, exist_ok=True)
        with TRADES_FILE.open("a") as f:
            f.write(json.dumps({"mint": rec["mint"], "symbol": rec.get("symbol", "?"), "closed": time.time(),
                                "feat": rec.get("feat", {}), "path": rec["path"],
                                "pnl_pct": rec.get("pnl_pct", 0)}) + "\n")
        st = self.state
        st.learn_new += 1
        self.dirty = True
        if self.s["learn_on"] and st.learn_new >= self.s["learn_every"]:
            self.spawn(self.learn(auto=True))

    async def learn(self, auto: bool = False, min_trades: int = LEARN_MIN_TRADES):
        st = self.state
        trades = await asyncio.to_thread(load_trades, int(self.s["learn_window"]))
        if len(trades) < min_trades:
            if not auto:
                self.notify(f"🧠 Noch zu wenig Daten: {len(trades)} von mindestens {min_trades} Trades.")
            return
        st.learn_new = 0
        self.dirty = True
        res = await asyncio.to_thread(analyze, trades, dict(self.s))
        size = self.s["trade_size_sol"]
        head = (f"🧠 <b>Auswertung der letzten {res['n']} Trades ({self.tag})</b>\n"
                f"Jetzige Regeln: Ø {res['cur_avg'] * 100:+.1f} % pro Trade · Trefferquote "
                f"{res['cur_win'] * 100:.0f} % · ≈ {res['cur_sum'] * size:+.3f} SOL bei {size:g} SOL Einsatz")
        if not res["changes"]:
            st.proposal = None
            self.notify(head + "\n\n✅ Keine Änderung gefunden, die sicher besser gewesen wäre. Alles bleibt.")
            return
        pid = str(int(time.time()))
        st.proposal = {"id": pid, "changes": {k: v[1] for k, v in res["changes"].items()}, "created": time.time()}
        self.dirty = True
        lines = [head, "", "💡 <b>Vorschlag:</b>"]
        for k, (old, new) in res["changes"].items():
            lines.append(f"• {SETTING_LABELS[k]}: <b>{old:g} → {new:g}</b>")
        lines += ["", f"Mit diesen Regeln wären es gewesen: Ø {res['new_avg'] * 100:+.1f} % pro Trade · "
                      f"≈ {res['new_sum'] * size:+.3f} SOL"
                      + (f" · {res['skipped']} Coins nicht gekauft" if res["skipped"] else ""),
                  "<i>Rückblick auf vergangene Trades – keine Garantie für die Zukunft.</i>",
                  "", "Übernehmen?"]
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Ja, übernehmen", callback_data=f"la:{pid}"),
                                    InlineKeyboardButton("❌ Nein", callback_data=f"lr:{pid}")]])
        self.spawn(self.notify_fn("\n".join(lines), kb))

    def answer_proposal(self, pid: str, accept: bool) -> str:
        st = self.state
        p = st.proposal
        if not p or p["id"] != pid:
            return "Dieser Vorschlag ist nicht mehr aktuell."
        st.proposal = None
        if not accept:
            st.save()
            return "❌ Abgelehnt – alle Einstellungen bleiben, wie sie sind."
        lines = []
        for k, v in p["changes"].items():
            if k in DEFAULT_SETTINGS:
                old = st.settings[k]
                st.settings[k] = int(v) if isinstance(DEFAULT_SETTINGS[k], int) else float(v)
                lines.append(f"• {SETTING_LABELS[k]}: {old:g} → {st.settings[k]:g}")
        st.save()
        return "✅ Übernommen:\n" + "\n".join(lines)

    # ---------- Positionen
    def value_of(self, pos: dict, tokens: float) -> float:
        """Was man für `tokens` nach Gebühr, Slippage und Priority Fee bekäme."""
        if tokens <= 0:
            return 0.0
        s = self.s
        k = (1 - s["fee_pct"] / 100) * (1 - s["slippage_pct"] / 100)
        raw = curve_sell(pos["v_sol"], pos["v_tokens"], tokens) if pos["src"] == "curve" \
            else tokens * pos.get("dex_price", 0.0)
        return max(raw * k - s["priority_fee_sol"], 0.0)

    def current_price(self, pos: dict) -> float:
        if pos["src"] == "curve":
            return spot_price(pos["v_sol"], pos["v_tokens"])
        return pos.get("dex_price", 0.0)

    async def check_position(self, mint: str, pos: dict):
        if pos.get("status") != "open" or pos.get("busy") or time.time() < pos.get("retry_at", 0):
            return
        s = self.s
        if self.current_price(pos) <= 0:
            return
        pos["last_value"] = self.value_of(pos, pos["tokens"])
        self.dirty = True
        if pos["stage"] == 0:
            change = (pos["last_value"] / pos["cost_sol"] - 1) * 100 if pos["cost_sol"] else 0.0
            pos["last_change"] = change
            pos["peak_change"] = max(pos.get("peak_change", 0.0), change)
            if change >= s["tp_price_pct"]:
                self.start_sell(mint, s["tp_sell_pct"], 3, f"🎯 {change:+.0f} % nach Kosten erreicht")
                return
            if s["stop_loss_pct"] > 0 and change <= -s["stop_loss_pct"]:
                self.start_sell(mint, 100, None, f"🛑 Stop-Loss ({change:+.0f} %)")
                return
            held_min = (time.time() - pos["opened"]) / 60
            if s["time_stop_min"] > 0 and held_min >= s["time_stop_min"]:
                self.start_sell(mint, 100, None, f"⏱ Zeit-Stopp nach {held_min:.0f} min ({change:+.0f} %)")
                return
        elif pos["stage"] == 3 and pos.get("moon_base", 0) > 0 and s["tp4_sell_pct"] > 0:
            if pos["last_value"] >= pos["moon_base"] * s["tp4_moon_x"]:
                self.start_sell(mint, s["tp4_sell_pct"], 4, f"🌙 Moonbag hat {s['tp4_moon_x']:g}x gemacht")

    def start_sell(self, mint: str, pct: float, new_stage, reason: str, rug: bool = False):
        pos = self.state.positions.get(mint)
        if not pos or pos.get("busy") or pos.get("status") != "open":
            return False
        pct = min(max(pct, 0), 100)
        if pct >= 100:
            new_stage = None
        pos["busy"] = True
        self.spawn(self.exec_sell(mint, pct, new_stage, reason, rug))
        return True

    async def exec_sell(self, mint: str, pct: float, new_stage, reason: str, rug: bool):
        st, s = self.state, self.s
        pos = st.positions.get(mint)
        if not pos:
            return
        full = new_stage is None
        sig = ""
        try:
            if LIVE:
                amount = "100%" if full else f"{pct:g}%"
                res = await self.live_trade("sell", mint, amount, False, "auto")
                proceeds, sold, sig = res["sol"], -res["tokens"], res["sig"]
                if sold <= 0:
                    raise TradeError("keine Token verkauft")
            else:
                await asyncio.sleep(s["sim_delay_s"])
                sold = pos["tokens"] if full else pos["tokens"] * pct / 100
                proceeds = self.value_of(pos, sold) if self.current_price(pos) > 0 else 0.0
                st.balance_sol += proceeds
        except Exception as e:
            pos["busy"] = False
            pos["fails"] = pos.get("fails", 0) + 1
            pos["retry_at"] = time.time() + 5
            self.dirty = True
            if rug and pos["fails"] >= 3:
                await self.finish_close(mint, 0.0, "Liquidität weg (Rug) – Rest wertlos", "")
                return
            if pos["fails"] in (1, 5) or pos["fails"] % 20 == 0:
                self.notify(f"⚠️ <b>{self.tag}-Verkauf fehlgeschlagen – {html.escape(pos['symbol'])}</b> "
                            f"(Versuch {pos['fails']})\n{html.escape(str(e))}\nIch versuche es weiter.")
            return
        pos["fails"] = 0
        await self.refresh_wallet(force=True)
        if full:
            await self.finish_close(mint, proceeds, reason, sig)
        else:
            self.finish_partial(mint, pos, pct, sold, proceeds, new_stage, reason, sig)

    def finish_partial(self, mint, pos, pct, sold, proceeds, new_stage, reason, sig):
        st = self.state
        pos["tokens"] = max(pos["tokens"] - sold, 0.0)
        pos["taken_sol"] += proceeds
        pos["stage"] = new_stage
        pos["busy"] = False
        pos["last_value"] = self.value_of(pos, pos["tokens"])
        if new_stage == 3:
            pos["moon_base"] = pos["last_value"]
        st.history.append({"kind": "teil", "symbol": pos["symbol"], "mint": mint, "stage": new_stage,
                           "amount_sol": proceeds, "closed": time.time()})
        self.dirty = True
        gain = pos["taken_sol"] - pos["cost_sol"]
        if new_stage == 3:
            extra = (f"🌙 Rest ({100 - pct:g} %) bleibt als Moonbag. Bei {self.s['tp4_moon_x']:g}x "
                     f"verkaufe ich {self.s['tp4_sell_pct']:g} % davon.")
        else:
            extra = "🖐 Der Rest bleibt unberührt – verkaufen mit dem Knopf unten."
        tx = f' · <a href="https://solscan.io/tx/{sig}">Transaktion</a>' if sig else ""
        self.notify(
            f"💰 <b>{self.tag}-VERKAUF {pct:g} % – {html.escape(pos['symbol'])}</b>\n{html.escape(reason)}\n"
            f"Erlös {proceeds:.4f} SOL · bisher gesichert {gain:+.4f} SOL{tx}\n{extra}\n"
            f"Guthaben: {st.balance_sol:.4f} SOL",
            mint if pos["tokens"] > 0 else None
        )

    async def finish_close(self, mint: str, proceeds: float, reason: str, sig: str):
        st, s = self.state, self.s
        pos = st.positions.pop(mint, None)
        if not pos:
            return
        total = pos["taken_sol"] + proceeds
        pnl = total - pos["cost_sol"]
        pnl_pct = (total / pos["cost_sol"] - 1) * 100 if pos["cost_sol"] else 0.0
        st.roll_day()
        st.day["pnl"] = st.day.get("pnl", 0.0) + pnl
        st.history.append({"kind": "zu", "symbol": pos["symbol"], "mint": mint, "pnl_sol": pnl,
                           "pnl_pct": pnl_pct, "stage": pos["stage"], "reason": reason, "closed": time.time()})
        self.dirty = True
        rec = {k: pos.get(k) for k in ("mint", "symbol", "feat", "path", "tokens0", "cost_sol", "opened",
                                       "v_sol", "v_tokens", "src", "dex_price")}
        rec["pnl_pct"] = pnl_pct
        if rec.get("tokens0") and rec.get("src") == "curve" and time.time() - pos["opened"] < SHADOW_S:
            st.shadow[mint] = rec          # weiter beobachten, Abo bleibt
        else:
            self.finalize_trade(rec)
            await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})
        tx = f' · <a href="https://solscan.io/tx/{sig}">Transaktion</a>' if sig else ""
        self.notify(
            f"{'✅' if pnl >= 0 else '❌'} <b>{self.tag}: geschlossen – {html.escape(pos['symbol'])}</b>\n"
            f"{html.escape(reason)}\nErgebnis: {pnl_pct:+.1f} % ({pnl:+.4f} SOL){tx}\n"
            f"Heute: {st.day['pnl']:+.4f} SOL · Guthaben: {st.balance_sol:.4f} SOL"
        )
        limit = s["max_daily_loss_sol"]
        if limit > 0 and st.day["pnl"] <= -limit and not st.paused:
            st.paused = True
            self.notify(f"⏸ <b>Tagesverlust von {limit:g} SOL erreicht – Käufe pausiert.</b>\n"
                        "Offene Positionen werden weiter verwaltet. Weiter mit /weiter.")

    async def manual_sell(self, query: str) -> str:
        q = query.strip().lower()
        match = [m for m, p in self.state.positions.items() if m.lower() == q or p["symbol"].lower() == q]
        if not match:
            if LIVE and len(query.strip()) >= 30:
                mint = query.strip()
                if not valid_pubkey(mint):
                    return (f"Das ist keine gültige Coin-Adresse ({len(mint)} Zeichen). "
                            "Bitte komplett kopieren oder den Knopf unter /wallet benutzen.")
                try:
                    held = await self.token_balance(mint)
                except Exception as e:
                    return f"Wallet nicht prüfbar: {e}"
                if held <= 0:
                    return "Diese Token liegen nicht in der Wallet."
                self.spawn(self.sell_orphan(mint, mint[:6] + "…"))
                return "Nicht vom Bot verwaltete Token – Verkauf läuft, Ergebnis kommt gleich."
            return "Keine offene Position mit diesem Namen. Für vergessene Token: /verkaufen ADRESSE (siehe /wallet)."
        pos = self.state.positions[match[0]]
        if pos.get("status") != "open":
            return "Kauf läuft noch – gleich nochmal versuchen."
        if not self.start_sell(match[0], 100, None, "✋ Manuell verkauft"):
            return "Für diese Position läuft gerade schon ein Verkauf."
        return "Verkauf läuft – Ergebnis kommt gleich als Nachricht."

    async def emergency_stop(self) -> int:
        self.state.paused = True
        self.dirty = True
        n = 0
        for mint in list(self.state.positions):
            if self.start_sell(mint, 100, None, "🚨 Not-Aus"):
                n += 1
        self.state.save()
        return n

    # ---------- Start: Live-Zustand mit der Chain abgleichen
    async def reconcile(self):
        for mint, pos in list(self.state.positions.items()):
            pos["busy"] = False
            if not LIVE:
                if pos.get("status") in ("buying", "unclear"):
                    self.state.positions.pop(mint, None)
                    self.state.balance_sol += pos["cost_sol"]
                continue
            try:
                held = await self.token_balance(mint)
            except Exception as e:
                log.warning("Abgleich %s: %s", mint[:6], e)
                continue
            if held <= 0:
                if pos.get("status") in ("buying", "unclear"):
                    self.state.positions.pop(mint, None)
                else:
                    await self.finish_close(mint, 0.0, "Nach Neustart keine Token mehr in der Wallet", "")
            else:
                if pos.get("status") in ("buying", "unclear"):
                    pos.update(status="open", tokens=held, entry_price=pos["cost_sol"] / held)
                pos["tokens"] = held
        await self.refresh_wallet(force=True)
        self.state.save()

    # ---------- Regelmäßige Aufgaben (jede Sekunde)
    async def housekeeping(self):
        now = time.time()
        await self.refresh_sol_price()
        await self.refresh_wallet()
        for mint, c in list(self.watch.items()):
            if now - c["created"] > self.s["max_age_s"]:
                await self.drop(mint, c.get("why", "?"), final=False)
        stale = [m for m, p in self.state.positions.items()
                 if p.get("status") == "open" and now - p.get("last_event", 0) > STALE_SECONDS]
        if stale and now - self.last_dex_poll > 10:
            self.last_dex_poll = now
            await self.poll_dex(stale)
        for mint, pos in list(self.state.positions.items()):
            if pos.get("status") == "unclear":
                if now >= pos.get("check_at", 0):
                    await self.check_unclear(mint, pos)
            elif pos["stage"] == 0 or pos.get("fails"):
                await self.check_position(mint, pos)
        for mint, sh in list(self.state.shadow.items()):
            if now - sh.get("opened", 0) >= SHADOW_S:
                self.state.shadow.pop(mint, None)
                self.finalize_trade(sh)
                self.dirty = True
                if mint not in self.state.positions:
                    await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})
        p = self.state.proposal
        if p and now - p.get("created", now) > 86400:
            self.state.proposal = None
            self.dirty = True
        await self.daily_report()
        if self.dirty and now - self.last_save > 5:
            self.state.save()
            self.last_save, self.dirty = now, False

    async def check_unclear(self, mint: str, pos: dict):
        """Kauf war nicht bestätigbar: in der Wallet nachsehen, ob die Token da sind."""
        pos["check_at"] = time.time() + 20
        try:
            held = await self.token_balance(mint)
        except Exception as e:
            log.warning("Unklarer Kauf %s: %s", mint[:6], e)
            return
        if held > 0:
            cost = pos["cost_sol"]
            pos.update(status="open", tokens=held, entry_price=cost / held, opened=time.time(), tokens0=held)
            pos["last_value"] = self.value_of(pos, held)
            self.dirty = True
            self.notify(f"🟢 <b>LIVE-Kauf doch durchgegangen – {html.escape(pos['symbol'])}</b>\n"
                        f"{held:,.0f} Token in der Wallet. Ich verwalte die Position jetzt normal.\n"
                        f"(Kosten geschätzt mit {cost:g} SOL)", mint)
            return
        pos["checks"] = pos.get("checks", 0) + 1
        if pos["checks"] >= 3:
            self.state.positions.pop(mint, None)
            self.state.stats["failed"] = self.state.stats.get("failed", 0) + 1
            self.dirty = True
            await self.send({"method": "unsubscribeTokenTrade", "keys": [mint]})
            await self.refresh_wallet(force=True)
            self.notify(f"⚠️ <b>LIVE-Kauf nicht durchgegangen – {html.escape(pos['symbol'])}</b>\n"
                        "Keine Token in der Wallet. Es wurde nichts gekauft.")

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
                    if pos.get("status") == "open":
                        self.record(pos)
                    if liq < 500:
                        if LIVE:
                            self.start_sell(m, 100, None, "Liquidität weg (Rug)", rug=True)
                        else:
                            await self.finish_close(m, 0.0, "Liquidität weg (Rug) – Rest wertlos", "")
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
        lines = [f"☀️ <b>Täglicher Hinweis ({self.tag}) – {len(st.positions)} Trades laufen noch</b>"]
        if manual:
            lines.append("\n🖐 <b>Bitte manuell schließen</b> (Bot verkauft hier nichts mehr):")
            lines += [f"• {html.escape(p['symbol'])} – Rest ≈ {p['last_value']:.4f} SOL · "
                      f"<code>/verkaufen {html.escape(p['symbol'])}</code>" for p in manual]
        if running:
            lines.append("\n▶️ <b>Laufen automatisch weiter:</b>")
            lines += [f"• {html.escape(p['symbol'])} – {'Moonbag' if p['stage'] == 3 else 'aktiv'} · "
                      f"Rest ≈ {p['last_value']:.4f} SOL" for p in running]
        lines.append("\nZum Verkaufen auf den Coin tippen.")
        btns = [(p["mint"], f"💰 {p['symbol']} ≈ {p['last_value']:.3f}") for p in manual + running
                if p.get("status") == "open"]
        self.spawn(self.notify_fn("\n".join(lines)[:4000], sell_kb(btns[:40])))


# --------------------------------------------------------------------------- PumpPortal-Verbindung

async def pumpportal_loop(engine: Engine):
    delay = 5
    url = PUMPPORTAL_WS + (f"?api-key={API_KEY}" if API_KEY else "")
    while True:
        if not ALLOWED_CHAT_ID:
            await asyncio.sleep(10)
            continue
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_size=2**20) as ws:
                engine.ws = ws
                engine.connected = True
                delay = 5
                await engine.send({"method": "subscribeNewToken"})
                keys = list(engine.state.positions) + list(engine.watch) + list(engine.state.shadow)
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
                await update.effective_message.reply_text(
                    f"Deine Chat-ID ist: {update.effective_chat.id}\n"
                    "Trag sie bei Railway als Variable TELEGRAM_CHAT_ID ein, dann startet der Bot.")
            return
        await fn(update, ctx)
    return wrapper


def help_text() -> str:
    mode = "🔴 <b>LIVE – echtes Geld</b>" if LIVE else "🧪 TESTMODUS (realistische Kosten)"
    return (
        f"🚀 <b>Ultra-Sniper</b> – {mode}\n"
        "Kauft ganz neue pump.fun-Coins (max. 2 min alt).\n\n"
        "/status – Guthaben, Verbindung, Tagesergebnis\n"
        "/positionen – offene Positionen\n"
        "/verlauf – letzte Verkäufe\n"
        "/statistik – gefunden, gekauft, woran Coins scheitern\n"
        "/wallet – Trading-Wallet inkl. vergessener Token\n"
        "/aufraeumen – vergessene Token verkaufen\n"
        "/einstellungen – alle Regeln\n"
        "🧠 /lernen – Stand des Selbstlernens, /lernen jetzt – sofort auswerten\n"
        "/set name wert – Regel ändern, z. B. <code>/set trade_size_sol 0.05</code>\n"
        "/verkaufen SYMBOL – Position sofort verkaufen\n"
        "/pause, /weiter – Käufe stoppen/starten\n"
        "🚨 /stopp – NOT-AUS: pausieren und ALLES verkaufen\n"
        "/reset ja – Aufzeichnungen zurücksetzen"
    )


def eng(ctx) -> Engine:
    return ctx.application.bot_data["engine"]


@guard
async def cmd_start(update, ctx):
    await update.message.reply_html(help_text())


@guard
async def cmd_status(update, ctx):
    e = eng(ctx)
    st = e.state
    active = [p for p in st.positions.values() if p["stage"] == 0]
    moon = [p for p in st.positions.values() if p["stage"] == 3]
    manual = [p for p in st.positions.values() if p["stage"] == 4]
    open_val = sum(p.get("last_value", 0) for p in st.positions.values())
    total = st.balance_sol + open_val
    closed = [h for h in st.history if h.get("kind") == "zu"]
    winners = {h["mint"] for h in st.history if h.get("kind") == "teil" and h.get("stage") == 3}
    losers = [h for h in closed if h.get("stage", 0) == 0 and h["pnl_sol"] < 0]
    decided = len(winners) + len(losers)
    rate = f"{len(winners) / decided * 100:.0f} %" if decided else "–"
    pnl_all = sum(h["pnl_sol"] for h in closed)
    mode = "🔴 LIVE" if LIVE else "🧪 TEST"
    await update.message.reply_html(
        f"📊 <b>Status {mode}</b> {'⏸ pausiert' if st.paused else '▶️ läuft'} · "
        f"pump.fun {'🟢 verbunden' if e.connected else '🔴 getrennt'}\n"
        f"Freies Guthaben: {st.balance_sol:.4f} SOL\n"
        f"Offen: {len(active)} aktiv · {len(moon)} Moonbags · {len(manual)} manuell schließen\n"
        f"Wert offener Trades ≈ {open_val:.4f} SOL · Gesamt ≈ {total:.4f} SOL\n"
        f"Heute: {st.pnl_today():+.4f} SOL (Grenze −{st.settings['max_daily_loss_sol']:g}) · "
        f"abgeschlossen gesamt: {pnl_all:+.4f} SOL\n"
        f"Gewinnmitnahmen: {len(winners)} · Verluste: {len(losers)} · Quote {rate}\n"
        f"Käufe heute: {st.buys_today()}/{st.settings['max_trades_per_day']} · "
        f"gerade beobachtet: {len(e.watch)} Coins"
    )


@guard
async def cmd_wallet(update, ctx):
    e = eng(ctx)
    if not WALLET:
        await update.message.reply_text("Keine WALLET_ADDRESS eingetragen (nur Testmodus).")
        return
    if not valid_pubkey(WALLET):
        await update.message.reply_text(
            f"WALLET_ADDRESS in Railway ist ungültig ({len(WALLET)} Zeichen, beginnt mit {WALLET[:4]}…). "
            "Dort muss die Wallet-Adresse (Public Key) stehen – nicht API-Key oder Private Key.")
        return
    try:
        sol = await e.wallet_sol()
        bal = f"{sol:.4f} SOL"
    except Exception as ex:
        bal = f"nicht abrufbar ({ex})"
    kb_rows = []
    lines = [f"👛 <b>Trading-Wallet</b> ({'LIVE' if LIVE else 'nur angezeigt, Testmodus'})",
             f"<code>{html.escape(WALLET)}</code>", f"SOL: {bal}"]
    try:
        held = await e.wallet_tokens()
        rows = await e.orphans()
        managed = [m for m in held if m in e.state.positions] if LIVE else []
        lines.append(f"\nToken in der Wallet: {len(held)} · davon vom Bot verwaltet: {len(managed)}")
        if rows and LIVE:
            total = sum(r["value"] for r in rows)
            lines.append(f"\n⚠️ <b>Nicht verwaltet: {len(rows)}</b> (≈ {total:.4f} SOL)")
            for r in rows[:25]:
                lines.append(f"• {html.escape(r['symbol'])} ≈ {r['value']:.4f} SOL")
                kb_rows.append((r["mint"], f"🧹 {r['symbol']} ≈ {r['value']:.3f}"))
            lines.append("\nZum Verkaufen auf den Coin tippen · alle auf einmal: <code>/aufraeumen ja</code>")
        elif LIVE:
            lines.append("✅ Keine vergessenen Token.")
    except Exception as ex:
        lines.append(f"\nToken nicht abrufbar: {html.escape(str(ex))}")
    lines.append(f"<a href=\"https://solscan.io/account/{WALLET}\">auf Solscan ansehen</a>")
    await update.message.reply_html("\n".join(lines)[:4000], disable_web_page_preview=True,
                                    reply_markup=sell_kb(kb_rows))


@guard
async def cmd_cleanup(update, ctx):
    e = eng(ctx)
    if not LIVE:
        await update.message.reply_text("Nur im Live-Modus.")
        return
    try:
        rows = await e.orphans()
    except Exception as ex:
        await update.message.reply_text(f"Wallet nicht prüfbar: {ex}")
        return
    if not rows:
        await update.message.reply_text("✅ Keine vergessenen Token in der Wallet.")
        return
    if ctx.args[:1] != ["ja"]:
        total = sum(r["value"] for r in rows)
        await update.message.reply_text(
            f"{len(rows)} nicht verwaltete Token (≈ {total:.4f} SOL). Alle verkaufen: /aufraeumen ja")
        return
    for r in rows:
        e.spawn(e.sell_orphan(r["mint"], r["symbol"]))
        await asyncio.sleep(1)
    await update.message.reply_text(f"🧹 Verkaufe {len(rows)} vergessene Token – Ergebnisse kommen einzeln.")


@guard
async def cmd_positions(update, ctx):
    st = eng(ctx).state
    if not st.positions:
        await update.message.reply_text("Keine offenen Positionen.")
        return
    lines = []
    for p in sorted(st.positions.values(), key=lambda x: x["stage"])[-40:]:
        tag = {0: "•", 3: "🌙", 4: "🖐"}.get(p["stage"], "•")
        if p.get("status") in ("buying", "unclear"):
            tag = "⏳" if p.get("status") == "buying" else "❓"
        mins = (time.time() - p["opened"]) / 60
        lines.append(f"{tag} <a href=\"https://pump.fun/coin/{p['mint']}\">{html.escape(p['symbol'])}</a> "
                     f"{p.get('last_change', 0):+.0f} % · Rest ≈ {p['last_value']:.4f} SOL · "
                     f"gesichert {p['taken_sol']:.4f} · {mins:.0f} min")
    btns = [(p["mint"], f"💰 {p['symbol']} ≈ {p['last_value']:.3f}")
            for p in sorted(st.positions.values(), key=lambda x: x["stage"])[-40:] if p.get("status") == "open"]
    lines.append("\nZum Verkaufen auf den Coin tippen:" if btns else "")
    await update.message.reply_html("\n".join(lines), disable_web_page_preview=True, reply_markup=sell_kb(btns))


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
    msgs = S.get("msgs", 0)
    cost = msgs / 10_000 * DATA_COST_PER_10K
    lines = [
        f"📈 <b>Statistik seit {since}</b> ({hours:.1f} h)",
        f"Neue pump.fun-Coins: <b>{found}</b>{per_day(found)}",
        f"Gekauft: <b>{bought}</b>{per_day(bought)} · fehlgeschlagen: {S.get('failed', 0)}",
        f"Datenstrom: {msgs:,} Nachrichten ≈ {cost:.3f} SOL Kosten{per_day(cost) if hours >= 1 else ''}"
        if API_KEY else "Datenstrom: ohne API-Key (kostenlos)",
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


def parse_set(args: list[str]):
    """Liest '/set name wert' großzügig: Groß/klein, '=', 'SOL'/'%' egal. -> (key, wert) oder Fehlertext."""
    import difflib
    import re
    text = " ".join(args).replace("=", " ").replace("\u2014", "_").replace("\u2013", "_")
    m = re.match(r"\s*([A-Za-z0-9_\-]+)\s+(-?[0-9]+(?:[.,][0-9]+)?)", text)
    if not m:
        return None, "So geht's: /set name wert – z. B. /set max_daily_loss_sol 1\nNamen siehst du unter /einstellungen."
    key = m.group(1).lower().replace("-", "_")
    if key not in DEFAULT_SETTINGS:
        near = difflib.get_close_matches(key, list(DEFAULT_SETTINGS), n=1, cutoff=0.6)
        hint = f"\nMeintest du: /set {near[0]} {m.group(2)}" if near else "\nNamen siehst du unter /einstellungen."
        return None, f"Unbekannte Einstellung „{m.group(1)}“.{hint}"
    val = float(m.group(2).replace(",", "."))
    if isinstance(DEFAULT_SETTINGS[key], int):
        val = int(val)
    if val < 0:
        return None, "Bitte eine positive Zahl angeben."
    return (key, val), None


@guard
async def cmd_set(update, ctx):
    e = eng(ctx)
    parsed, err = parse_set(ctx.args)
    if err:
        await update.message.reply_text(err)
        return
    key, val = parsed
    old = e.state.settings.get(key)
    e.state.settings[key] = val
    e.state.save()
    note = " (gilt nach /reset ja, nur Testmodus)" if key == "start_balance_sol" else ""
    await update.message.reply_text(f"✅ {SETTING_LABELS[key]}: {old:g} → {val:g}{note}")


@guard
async def cmd_learn(update, ctx):
    e = eng(ctx)
    n = len(await asyncio.to_thread(load_trades, 100000))
    if ctx.args[:1] == ["jetzt"]:
        await update.message.reply_text("🧠 Werte aus … (dauert ein paar Sekunden)")
        await e.learn(auto=False, min_trades=30)
        return
    s = e.s
    await update.message.reply_html(
        f"🧠 <b>Selbstlernen</b> {'an' if s['learn_on'] else 'aus'}\n"
        f"Gesammelte Trades: {n} · in Nachbeobachtung: {len(e.state.shadow)}\n"
        f"Nächste Auswertung nach {max(int(s['learn_every']) - e.state.learn_new, 0)} weiteren Trades "
        f"(ab {LEARN_MIN_TRADES} gesamt) · ausgewertet werden die letzten {int(s['learn_window'])}\n\n"
        "Der Bot ändert nie selbst etwas – du bekommst einen Vorschlag mit Ja/Nein.\n"
        "Sofort auswerten (ab 30 Trades): /lernen jetzt")


@guard
async def cmd_sell(update, ctx):
    if not ctx.args:
        await update.message.reply_text("So geht's: /verkaufen SYMBOL")
        return
    await update.message.reply_text(await eng(ctx).manual_sell(" ".join(ctx.args)))


@guard
async def cmd_stop(update, ctx):
    n = await eng(ctx).emergency_stop()
    await update.message.reply_text(
        f"🚨 NOT-AUS: Käufe pausiert, {n} Position(en) werden verkauft. Ergebnisse kommen als Nachricht.\n"
        "Wieder starten mit /weiter.")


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
    extra = f"\n🔴 LIVE – Einsatz {e.s['trade_size_sol']:g} SOL pro Kauf." if LIVE else ""
    await update.message.reply_text("▶️ Käufe laufen wieder." + extra)


@guard
async def cmd_reset(update, ctx):
    e = eng(ctx)
    if ctx.args[:1] != ["ja"]:
        await update.message.reply_text("Löscht alle Aufzeichnungen. Zum Bestätigen: /reset ja")
        return
    if LIVE and e.state.positions:
        await update.message.reply_text("Im Live-Modus erst alle Positionen schließen (/stopp), dann /reset ja.")
        return
    e.state.reset()
    await e.refresh_wallet(force=True)
    e.state.save()
    await update.message.reply_text(f"Zurückgesetzt. Guthaben: {e.state.balance_sol:g} SOL.")


def sell_kb(items: list) -> InlineKeyboardMarkup | None:
    """items: [(mint, beschriftung)] -> Knöpfe, zwei pro Reihe."""
    btns = [InlineKeyboardButton(label[:40], callback_data=f"s:{mint}") for mint, label in items if mint]
    if not btns:
        return None
    return InlineKeyboardMarkup([btns[i:i + 2] for i in range(0, len(btns), 2)])


def label_for(e: Engine, mint: str) -> str:
    pos = e.state.positions.get(mint)
    return pos["symbol"] if pos else mint[:6] + "…"


@guard
async def on_button(update, ctx):
    q = update.callback_query
    data = q.data or ""
    e = eng(ctx)
    if data == "x":
        await q.answer("Abgebrochen")
        await q.edit_message_text("❌ Abgebrochen – nichts verkauft.")
        return
    kind, _, mint = data.partition(":")
    if kind in ("la", "lr"):
        await q.answer()
        await q.edit_message_text(e.answer_proposal(mint, kind == "la"))
        return
    if kind == "s":
        await q.answer()
        pos = e.state.positions.get(mint)
        if pos:
            info = f"Position {html.escape(pos['symbol'])} · Rest ≈ {pos.get('last_value', 0):.4f} SOL"
        else:
            info = f"Nicht vom Bot verwaltete Token <code>{html.escape(mint[:8])}…</code>"
        mode = "🔴 <b>Echtes Geld</b> – " if LIVE else "🧪 Test – "
        await q.message.reply_html(
            f"{mode}wirklich <b>100 %</b> verkaufen?\n{info}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✅ Ja, {label_for(e, mint)[:20]} verkaufen", callback_data=f"c:{mint}"),
                InlineKeyboardButton("❌ Abbrechen", callback_data="x")]]))
    elif kind == "c":
        await q.answer("Verkauf wird gestartet …")
        result = await e.manual_sell(mint)
        await q.edit_message_text(f"{label_for(e, mint)}: {result}")
    else:
        await q.answer()


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    """Jeder unerwartete Fehler bei einem Befehl wird gemeldet statt stillschweigend verschluckt."""
    log.error("Fehler bei Telegram-Befehl", exc_info=ctx.error)
    if ALLOWED_CHAT_ID:
        try:
            await ctx.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Interner Fehler: {type(ctx.error).__name__}: "
                                                        f"{str(ctx.error)[:300]}")
        except Exception:
            pass


async def housekeeping_job(ctx: ContextTypes.DEFAULT_TYPE):
    if not ALLOWED_CHAT_ID:
        return
    e = eng(ctx)
    try:
        await e.housekeeping()
    except Exception:
        log.exception("Fehler in housekeeping")


async def post_init(app: Application):
    client = httpx.AsyncClient(headers={"User-Agent": "ultrasniper/2.0", "Accept": "application/json"})

    async def notify(text: str, markup=None):
        if not ALLOWED_CHAT_ID:
            return
        try:
            await app.bot.send_message(ALLOWED_CHAT_ID, text, parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True, reply_markup=markup)
        except Exception:
            log.exception("Telegram-Nachricht fehlgeschlagen")

    state = State(STATE_FILE)
    if LIVE and state.fresh:
        state.settings.update(LIVE_START_OVERRIDES)
        state.paused = True   # Live startet beim allerersten Mal pausiert
    engine = Engine(state, client, notify)
    app.bot_data["client"] = client
    app.bot_data["engine"] = engine
    await engine.reconcile()
    app.job_queue.run_repeating(housekeeping_job, interval=1, first=2)
    app.bot_data["ws_task"] = asyncio.create_task(pumpportal_loop(engine))
    if ALLOWED_CHAT_ID:
        if LIVE:
            await notify(
                f"🔴 <b>Ultra-Sniper gestartet – LIVE mit echtem Geld</b>\n"
                f"Wallet <code>{html.escape(WALLET)}</code> · Guthaben {state.balance_sol:.4f} SOL\n"
                f"Einsatz {state.settings['trade_size_sol']:g} SOL · Tagesverlust-Grenze "
                f"{state.settings['max_daily_loss_sol']:g} SOL\n"
                + ("⏸ Käufe sind pausiert. Starten mit /weiter · Not-Aus jederzeit mit /stopp"
                   if state.paused else "▶️ Käufe laufen · Not-Aus jederzeit mit /stopp"))
        else:
            await notify("🧪 Ultra-Sniper gestartet (TESTMODUS mit realistischen Kosten). /start zeigt alle Befehle.")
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


COMMANDS = {}


async def on_plain_command(update, ctx):
    """Befehle, die Telegram nicht als Befehl erkennt (z. B. kopiert mit Formatierung) – trotzdem ausführen."""
    text = (update.effective_message.text or "").strip().strip("`").strip()
    parts = text.split()
    if not parts or not parts[0].startswith("/"):
        return
    name = parts[0][1:].split("@")[0].lower()
    fn = COMMANDS.get(name)
    if not fn:
        if authorized(update):
            await update.effective_message.reply_text("Unbekannter Befehl. Alle Befehle: /start")
        return
    ctx.args = [p.strip("`") for p in parts[1:] if p.strip("`")]
    await fn(update, ctx)


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN fehlt (Variable bei Railway eintragen).")
    if LIVE and not (API_KEY and WALLET):
        raise SystemExit("LIVE=1 braucht PUMPPORTAL_API_KEY und WALLET_ADDRESS (Variablen bei Railway).")
    if WALLET and not valid_pubkey(WALLET):
        raise SystemExit(f"WALLET_ADDRESS ist keine gültige Solana-Adresse ({len(WALLET)} Zeichen: "
                         f"{WALLET[:6]}…{WALLET[-4:]}). Bitte die Wallet-Adresse (Public Key) eintragen, "
                         "nicht API-Key oder Private Key.")
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for name, fn in [("start", cmd_start), ("hilfe", cmd_start), ("status", cmd_status),
                     ("positionen", cmd_positions), ("verlauf", cmd_history), ("statistik", cmd_stats),
                     ("wallet", cmd_wallet), ("einstellungen", cmd_settings), ("set", cmd_set),
                     ("lernen", cmd_learn), ("verkaufen", cmd_sell), ("aufraeumen", cmd_cleanup), ("stopp", cmd_stop), ("pause", cmd_pause),
                     ("weiter", cmd_resume), ("reset", cmd_reset)]:
        app.add_handler(CommandHandler(name, fn))
        COMMANDS[name] = fn
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^[\s`]*/"), on_plain_command))
    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
