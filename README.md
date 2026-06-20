# Revival Detector

Telegram bot for monitoring pump.fun/Solana tokens and detecting revival signals.

## What It Does

Revival Detector watches dead or beaten-down pump.fun tokens and looks for signs that they are coming back:

- ATH market cap confirmation through Birdeye, Codex, or GeckoTerminal fallback.
- Drop from ATH filter.
- DexScreener token discovery.
- DEX paid filtering.
- Buy/sell pressure.
- Liquidity and volume filters.
- Candlestick chart image in alerts.
- Signal grade: `A+`, `A`, `B`, `C`.

## Setup

```bash
cd /Users/ximayser/TelegramBots/RevivalDetector
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and set:

```env
TELEGRAM_BOT_TOKEN=your_bot_token
USE_BIRDEYE_API=true
BIRDEYE_API_KEY=your_birdeye_api_key
USE_CODEX_API=false
```

Never commit `.env`. It is ignored by `.gitignore`.

## Run

```bash
cd /Users/ximayser/TelegramBots/RevivalDetector
./restart_bot.sh
```

## Web Dashboard

Run the local dashboard:

```bash
cd /Users/ximayser/TelegramBots/RevivalDetector
./start_dashboard.sh
```

Open:

```text
http://localhost:8080/
```

The dashboard shows watchlist tokens, grades, ready status, charts, recent alerts, filters, and token details.

## Telegram Commands

- `/start` - main menu.
- `/version` - running version.
- `/scan` - scan and add candidates to watchlist.
- `/token <address_or_symbol>` - full token card.
- `/ready` - alert-ready tokens.
- `/watchlist` - all monitored tokens.
- `/why <address_or_symbol>` - explain why token is not ready.
- `/daily_report` - daily report now.
- `/export` - export watchlist as CSV.
- `/export json` - export watchlist as JSON.
- `/test_alert` - send a test alert with candlestick chart.
- `/errors` - recent warnings/errors.
- `/status` - bot health and counters.
- `/clear` - clear watchlist and alerts.

## Settings Commands

- `/set_min_ath 150000`
- `/set_min_drop 80`
- `/set_liquidity 5000`
- `/set_min_volume 50000`
- `/set_buy_ratio 1.3`
- `/set_cooldown 3600`
- `/set_scan_interval 300`

## Autostart On macOS

Install launchd service:

```bash
cd /Users/ximayser/TelegramBots/RevivalDetector
./install_launchd.sh
```

Remove launchd service:

```bash
./uninstall_launchd.sh
```

Logs:

```text
logs/revival_detector.log
logs/launchd.out.log
logs/launchd.err.log
```

## Data

Runtime state is saved in:

```text
data/state.json
```

Exports are saved in:

```text
data/exports/
```

Generated chart images are saved in:

```text
data/charts/
```

These paths are ignored by Git.

## Troubleshooting

If Telegram says another instance is running, stop duplicates:

```bash
pkill -f "/Users/ximayser/TelegramBots/RevivalDetector/main.py"
```

If charts do not appear, run:

```text
/test_alert
/errors
```

If `/scan` finds no alert-ready tokens, it can be normal: the bot blocks alerts unless ATH and drop filters are confirmed.
