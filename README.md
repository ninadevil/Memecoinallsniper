# Ultra-Sniper – Testmodus

Kauft ganz neue pump.fun-Coins (max. 2 Minuten alt) – **nur zum Schein**, kein echtes Geld, kein Private Key.

Datenquelle: PumpPortal-Livestream (jeder neue Coin + jeder Kauf/Verkauf in Echtzeit).
Holder, größter Holder, Liquidität und Kurs berechnet der Bot selbst. Der Kaufpreis wird mit der echten
Bonding-Curve-Formel simuliert (inkl. Kursbewegung durch den eigenen Kauf) plus 1 % Gebühr und 1 % Slippage.

## Regeln (Standard, alles per /set änderbar)

- Coin max. 2 min alt, Liquidität (echtes SOL in der Curve) ab 1.000 $
- max. 15 Holder, größter Holder max. 30 %, nicht kaufen wenn Entwickler verkauft hat
- Einsatz 0,2 SOL, jeden Coin nur einmal, max. 50 Positionen / 100 Käufe pro Tag
- +18 % → 90 % verkaufen, Rest = Moonbag; Moonbag 5x → 90 % davon verkaufen, Rest manuell
- Stop-Loss −10 %, Zeit-Stopp nach 5 min (nur vor der Gewinnmitnahme)
- Täglicher Hinweis um 9 Uhr auf offene Trades

## Einrichtung auf Railway

1. Neuen Telegram-Bot beim @BotFather anlegen (`/newbot`) → eigener Token.
2. Neues GitHub-Repository (z. B. `Ultra-sniper`, privat) → alle Dateien hochladen.
3. Railway: im Projekt „+ Create“ → „GitHub Repo“ → `Ultra-sniper`.
4. In der neuen Kachel: Variable `TELEGRAM_TOKEN` (neuer Token) → übernehmen → dem neuen Bot `/start` schreiben →
   `TELEGRAM_CHAT_ID` eintragen.
5. Eigenes Volume an diese Kachel: Mount path `/data`, Variable `DATA_DIR=/data`.

## Befehle

/status · /positionen · /verlauf · /statistik · /einstellungen · /set name wert · /verkaufen SYMBOL ·
/pause · /weiter · /reset ja
