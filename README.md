# Ultra-Sniper – Test & Live

Kauft ganz neue pump.fun-Coins (max. 2 Minuten alt) nach festen Regeln.

- **Ohne `LIVE=1`**: Testmodus, jetzt mit realistischen Kosten (1 % Gebühr je Trade, Priority Fee,
  Slippage, 2 s Verzögerung bis zur Ausführung).
- **Mit `LIVE=1`**: echte Trades über eine eigene PumpPortal-Lightning-Wallet.

Der Bot kennt **keinen Private Key**, nur den PumpPortal-API-Key und die öffentliche Wallet-Adresse.
Test und Live haben getrennte Speicherdateien (`state.json` / `state_live.json`).

## Schritt für Schritt live gehen

### 1. Trading-Wallet bei PumpPortal erstellen
1. pumpportal.fun öffnen → **Trading API** → **Create Wallet / Generate API Key**.
2. Du bekommst drei Dinge: **API-Key**, **Wallet-Adresse (Public Key)**, **Private Key**.
3. Alle drei sofort sicher speichern (Passwort-Manager). Die Seite zeigt sie nur einmal.
   Den Private Key brauchst du nur, falls du die Wallet später in Phantom importieren willst.
   Er gehört **nicht** zu Railway, in keinen Chat und auf kein GitHub.

### 2. Wallet aufladen
1. In Phantom → Senden → SOL → Wallet-Adresse aus Schritt 1 einfügen.
2. Nur so viel schicken, wie du komplett verlieren kannst.
3. Zuerst einen kleinen Testbetrag schicken und auf solscan.io prüfen, ob er ankommt.

### 3. Neuen Code auf GitHub
Im Repository `bot.py` und `README.md` durch die neuen Dateien ersetzen.
`requirements.txt`, `railway.json` und die Python-Versionsdatei bleiben unverändert.

### 4. Erst im Testmodus prüfen
In Railway (Kachel → Variables) eintragen:

| Variable | Wert |
|---|---|
| `PUMPPORTAL_API_KEY` | API-Key aus Schritt 1 |
| `WALLET_ADDRESS` | Wallet-Adresse aus Schritt 1 |

| `RPC_URL` | eigener Solana-RPC, z. B. kostenlos bei helius.dev → „RPC URL (Mainnet)“ |

Ohne `RPC_URL` nutzt der Bot den öffentlichen Solana-Server, der schnell „429 Too Many Requests“
meldet. Für Live unbedingt einen eigenen RPC eintragen.

`LIVE` noch **nicht** setzen. Nach dem Deploy: `/wallet` zeigt das Guthaben der neuen Wallet.
Ein paar Stunden laufen lassen und mit `/status` und `/statistik` prüfen, ob die Strategie
mit echten Kosten noch im Plus ist.

### 5. Live schalten
1. Variable `LIVE` = `1` hinzufügen → Railway startet neu.
2. Der Bot meldet sich mit „LIVE mit echtem Geld“ und ist beim ersten Mal **pausiert**.
   Startwerte für Live: Einsatz 0,05 SOL, max. 5 Positionen, max. 20 Käufe pro Tag,
   Tagesverlust-Grenze 0,3 SOL.
3. `/einstellungen` prüfen, ggf. mit `/set` anpassen.
4. `/weiter` → Käufe laufen.

### Zurück in den Testmodus
Variable `LIVE` löschen oder auf `0` setzen. Vorher offene Live-Positionen mit `/stopp` verkaufen.

## Sicherheit
- 🚨 `/stopp` = Not-Aus: pausiert und verkauft sofort alle Positionen.
- Tagesverlust-Grenze (`max_daily_loss_sol`): wird sie erreicht, pausiert der Bot automatisch.
- `reserve_sol`: so viel bleibt immer für Gebühren in der Wallet.
- Nach einem Neustart gleicht der Bot seine Positionen mit den Token in der Wallet ab.

## Kosten
- PumpPortal Lightning: 1 % pro Kauf und pro Verkauf
- Priority Fee pro Transaktion (Standard 0,0005 SOL)
- Datenstrom mit API-Key: 0,01 SOL pro 10.000 Nachrichten (wird von der Trading-Wallet abgebucht;
  `/statistik` zeigt den Verbrauch)

Gewinnmitnahme und Stop-Loss werden am **echten Verkaufswert nach allen Kosten** gemessen.
Direkt nach dem Kauf steht eine Position deshalb schon bei ca. −4 bis −5 %.

## Selbstlernen 🧠

Der Bot ändert **nie selbst** Einstellungen. Er schickt einen Vorschlag mit ✅ Ja / ❌ Nein.

- Jeder Trade wird mit Kaufdaten (Alter, Holder, größter Holder, Liquidität) und Kursverlauf gespeichert.
- Nach dem Verkauf beobachtet der Bot den Kurs weiter bis 15 min nach dem Kauf – so sieht er, was
  längeres Halten gebracht hätte.
- Alle `learn_every` (100) neuen Trades spielt er auf den letzten `learn_window` (300) Trades andere
  Gewinnmitnahme, Verkaufsmenge, Stop-Loss und Zeit-Stopp durch und prüft strengere Kauf-Filter.
- Vorgeschlagen wird nur, was in **beiden Hälften** der Daten besser war (Schutz vor Zufallstreffern),
  im Schnitt mind. 1 % pro Trade bringt und sich pro Wert höchstens um 2 Stufen ändert.
- Nie angefasst: Einsatz, Tagesverlust, Käufe pro Tag, Positionen. Stop-Loss wird nie abgeschaltet.
- Kauf-Filter werden nur strenger: Coins, die der Bot übersprungen hat, kennt er nicht.
- Ab 100 gesammelten Trades. Vorschläge verfallen nach 24 h.
- Test und Live lernen getrennt (`trades.jsonl` / `trades_live.jsonl`). `/reset` löscht die
  Lern-Daten nicht.

`/lernen` zeigt den Stand, `/lernen jetzt` wertet sofort aus (ab 30 Trades).

## Befehle
/status · /positionen · /verlauf · /statistik · /wallet · /einstellungen · /set name wert ·
/verkaufen SYMBOL · /pause · /weiter · /stopp · /aufraeumen ja · /reset ja

**Verkaufen per Knopf:** Kauf-Nachrichten, Teilverkäufe, `/positionen`, `/wallet` und der tägliche
Hinweis haben Verkaufsknöpfe. Antippen → „Wirklich 100 % verkaufen?“ → ✅ Ja oder ❌ Abbrechen.

`/wallet` listet alle Token in der Trading-Wallet und markiert die, die der Bot nicht verwaltet
(z. B. nach einem unklaren Kauf). Einzeln verkaufen mit `/verkaufen ADRESSE`, alle mit `/aufraeumen ja`.
