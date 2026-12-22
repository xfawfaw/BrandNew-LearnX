# BrandNew-LearningX

Standalone **autonomous VIP XAUUSD Telegram signal copier** built for an isolated MetaTrader 5 account (recommended: **Exness Standard Cent `XAUUSDc` / `USC`** or **Demo**).

Runs completely isolated from `EA-LearningX`:
- Separate folder & Git repo
- Separate MT5 IPC folder: `%APPDATA%\MetaQuotes\Terminal\Common\Files\BrandNew-LearningX` (queued `signals\` inbox)
- Separate MT5 `MagicNumber`: `20262222`
- Separate process signature: `src.brandnew_vip.main`

## Key Capabilities
- **Read-only Telethon Listener (`listener.py`):** Monitors `G1` (`VIP SCALPING XAUUSD`), `G2` (`VIP Day Trading`), and `G3` (`VIP Max Leverage`) live messages and edits without sending anything to VIP channels.
- **Math-First Multi-Group Parser (`parser.py`):**
  - Immune to Telegram custom animated emoji hiding `BUY`/`SELL`/`XAUUSD`.
  - Strips affiliate URLs and markdown links before extracting prices.
  - Rejects daily reports, rule posts, and non-Gold Forex pairs (`GBPJPY`, `EURUSD`, etc.).
  - Filters real analyst typos (e.g., `3648-4647-3646` -> drops `4647` outlier).
  - Detects analyst admin commands (`INVALID`, `CANCEL`, `BATAL`, `CLOSE ALL`, `GESER BE`).
- **Strict VIP `1-2-3-4-5` Pyramid (`pyramid.py`):**
  - Splits each zone into 5 weighted pending limit layers (`1,2,3,4,5` = `15` total units).
  - Total risk across all 5 layers capped at `MAX_RISK_PER_SIGNAL_PCT` (default `3.0%`), with hard reject at `HARD_MAX_RISK_PER_SIGNAL_PCT` (`6.0%`) to protect small Standard accounts.
  - Cross-group overlap guard (`OVERLAP_ZONE_USD=2.50`) prevents triple-stacking correlated signals.
  - Optional math-derived **Cicil** order (`CICIL_ENABLED=false` by default; `±$1.00` before zone edge, never parsed from text).
- **Dedicated MQL5 EA (`EA_BrandNew_VIP.mq5`):**
  - Queued inbox consumption (`signals/*.json`), atomic writes, and 48-bit signal dedup.
  - SOP `TP1` (`+20 pips`) 50% partial close + `BE + $0.30` lock, `TP2` SL ratchet to `TP1`, and runner trail.
  - Auto-invalidation (`G3`: `TP1`; `G1/G2`: `TP3`, SL hit, or `6h` TTL).
  - Exness HMR high-impact USD news blackout, rollover/weekend/Friday late guard, Friday `20:30 UTC` flatten, and triple-tier daily halt (`15%` realized / `20%` float DD / `15%` peak giveback).
- **Private Telegram Control Panel (`telegram_bot.py`):**
  - Live toggle between **`AUTO`** (default), **`CONFIRM`** (`[Execute]` / `[Skip]`), and **`PAUSE`**.
  - Per-group `G1/G2/G3` toggles, `Cicil` toggle, `/scorecard` (30-day per-group PnL/WR/PF), `/test_signal`, `/be`, `/cancel_pending`, `/close_all`, and `/unlock_halt`.

## Quickstart

### 1. Configure `.env`
```powershell
Copy-Item .env.example .env
```
Fill in:
- `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE` (from https://my.telegram.org)
- `TELEGRAM_BOT_TOKEN` (from `@BotFather`) and `TELEGRAM_ALLOWED_USER_IDS` (from `@userinfobot`)

### 2. Discover VIP Channel IDs (One-Time Login)
```powershell
.\scripts\run_bot.ps1   # creates .venv on first run if needed
.\.venv\Scripts\python.exe scripts\list_dialogs.py
```
Copy the exact `-100...` IDs for your 3 VIP channels into `VIP_G1_CHAT_ID`, `VIP_G2_CHAT_ID`, and `VIP_G3_CHAT_ID`.

### 3. Compile & Attach `EA_BrandNew_VIP.mq5`
```powershell
.\scripts\compile_ea.ps1
```
*(By default targets your standalone `C:\Program Files\MetaTrader 5` terminal so it stays isolated from `EA-LearningX`. Pass `-TerminalHint "EXNESS"` if you intentionally want the Exness terminal instead.)*

Open an `XAUUSDc` (Standard Cent) or Demo chart, enable **Algo Trading**, and attach `EA_BrandNew_VIP`.

### 4. Start Copier
```powershell
# Foreground:
.\scripts\run_bot.ps1

# Background (survives closing terminal):
.\scripts\start_background.ps1

# Stop:
.\scripts\stop_bot.ps1
```

## Risk Warning
- **Do NOT deposit 500K IDR (~$30) into a Standard account** for `1-2-3-4-5` pyramiding — minimum `0.01` lot units will trigger the hard risk reject cap. Use **Standard Cent (`USC`)** (`~3,000 USC`) or **Demo** first.
- Validate on **Demo for 1–2 weeks** and check `/scorecard` per group (`G1`, `G2`, `G3`) before going live.
