#!/usr/bin/env python3
"""
Revival Detector - Main Application
Monitors dead pump.fun tokens and detects revival patterns
"""

import os
import asyncio
import fcntl
import logging
import time
import json
import urllib.parse
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
from typing import Dict
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import Conflict, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes
)

from api_client import APIClient
from chart_renderer import render_candlestick_chart, render_pnl_card, render_daily_paper_card
from exporter import export_watchlist
from storage import StateStorage

# Load environment variables
load_dotenv()

PROJECT_DIR = Path(__file__).resolve().parent
LOG_DIR = PROJECT_DIR / "logs"
DATA_DIR = PROJECT_DIR / "data"
CHART_DIR = DATA_DIR / "charts"
EXPORT_DIR = DATA_DIR / "exports"
LOCK_FILE = DATA_DIR / "bot.lock"
LOCK_HANDLE = None
LOG_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)
CHART_DIR.mkdir(exist_ok=True)
EXPORT_DIR.mkdir(exist_ok=True)

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
file_handler = RotatingFileHandler(
    LOG_DIR / "revival_detector.log",
    maxBytes=1_000_000,
    backupCount=3
)
file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
logging.getLogger().addHandler(file_handler)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

# Bot token from environment
BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
APP_VERSION = "revival-detector-fix-2026-06-20-free-api-guard"

DEFAULT_SETTINGS = {
    'min_peak': 100000,
    'min_drop': 70,
    'min_holders': 200,
    'max_whale': 25,
    'dex_paid_only': True,
    'notification_enabled': True
}

class RevivalDetectorBot:
    def __init__(self):
        """Initialize the bot with handlers and data structures"""
        self.api_client = APIClient()
        self.user_settings: Dict[int, Dict] = {}  # user_id: settings
        self.monitored_tokens: Dict[str, Dict] = {}  # token_address: token_data
        self.alerts = []
        self.paper_journal = []
        self.alert_cooldowns: Dict[str, float] = {}
        self.alert_snapshots: Dict[str, Dict] = {}
        self.alert_cooldown_seconds = int(os.getenv('ALERT_COOLDOWN', '3600'))
        self.scan_interval_seconds = int(os.getenv('SCAN_INTERVAL', '300'))
        self.paper_trade_size = float(os.getenv('PAPER_TRADE_SIZE', '1000'))
        self.paper_balance = float(os.getenv('PAPER_BALANCE', '10000'))
        self.dashboard_url = os.getenv('DASHBOARD_URL', 'http://127.0.0.1:8086/')
        self.max_monitored_tokens = int(os.getenv('MAX_MONITORED_TOKENS', '1000'))
        self.started_at = datetime.utcnow()
        self.last_scan_at = None
        self.last_scan_found = 0
        self.last_scan_ready = 0
        self.daily_report_hour = int(os.getenv('DAILY_REPORT_HOUR', '20'))
        self.refresh_existing_limit = int(os.getenv('REFRESH_EXISTING_LIMIT', '20'))
        self.last_daily_report_date = None
        self.last_api_health_alert_at = {}
        self.storage = StateStorage(os.getenv('STATE_FILE', str(DATA_DIR / "state.json")))
        self.users_configuring_settings = set()
        self.monitoring_task = None
        self.app = (
            ApplicationBuilder()
            .token(BOT_TOKEN)
            .post_init(self.on_startup)
            .post_shutdown(self.on_shutdown)
            .build()
        )
        self.setup_handlers()

    def setup_handlers(self):
        """Setup all command and message handlers"""
        # Command handlers
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("help", self.help_command))
        self.app.add_handler(CommandHandler("version", self.version))
        self.app.add_handler(CommandHandler("settings", self.settings))
        self.app.add_handler(CommandHandler("scan", self.scan))
        self.app.add_handler(CommandHandler("chart", self.chart))
        self.app.add_handler(CommandHandler("token", self.token_detail))
        self.app.add_handler(CommandHandler("monitor", self.show_monitored))
        self.app.add_handler(CommandHandler("watchlist", self.watchlist))
        self.app.add_handler(CommandHandler("ready", self.ready))
        self.app.add_handler(CommandHandler("why", self.why))
        self.app.add_handler(CommandHandler("status", self.status))
        self.app.add_handler(CommandHandler("dashboard", self.dashboard))
        self.app.add_handler(CommandHandler("brief", self.brief))
        self.app.add_handler(CommandHandler("errors", self.errors))
        self.app.add_handler(CommandHandler("test_alert", self.test_alert))
        self.app.add_handler(CommandHandler("set_min_ath", self.set_min_ath))
        self.app.add_handler(CommandHandler("set_liquidity", self.set_liquidity))
        self.app.add_handler(CommandHandler("set_min_drop", self.set_min_drop))
        self.app.add_handler(CommandHandler("set_min_volume", self.set_min_volume))
        self.app.add_handler(CommandHandler("set_buy_ratio", self.set_buy_ratio))
        self.app.add_handler(CommandHandler("set_cooldown", self.set_cooldown))
        self.app.add_handler(CommandHandler("set_scan_interval", self.set_scan_interval))
        self.app.add_handler(CommandHandler("set_paper_size", self.set_paper_size))
        self.app.add_handler(CommandHandler("set_paper_balance", self.set_paper_balance))
        self.app.add_handler(CommandHandler("daily_report", self.daily_report))
        self.app.add_handler(CommandHandler("export", self.export))
        self.app.add_handler(CommandHandler("clear", self.clear_state))
        self.app.add_handler(CommandHandler("alerts", self.show_alerts))
        self.app.add_handler(CommandHandler("paper", self.show_paper_journal))
        self.app.add_handler(CommandHandler("top_paper", self.top_paper))
        self.app.add_handler(CommandHandler("cancel", self.cancel))

        # Button handlers
        self.app.add_handler(CallbackQueryHandler(self.button_handler))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.setup_filters))

        # Error handler
        self.app.add_error_handler(self.error_handler)

    async def on_startup(self, app: Application):
        """Initialize external clients and start background monitoring."""
        logger.info(f"Running {APP_VERSION}")
        self._load_state()
        await self.api_client.initialize()
        self.monitoring_task = asyncio.create_task(self._monitor_tokens_periodically(app))

    async def on_shutdown(self, app: Application):
        """Stop background work cleanly."""
        if self.monitoring_task:
            self.monitoring_task.cancel()
            try:
                await self.monitoring_task
            except asyncio.CancelledError:
                pass
        await self.api_client.close()

    def _get_user(self, update: Update):
        return update.effective_user

    def _get_message(self, update: Update):
        if update.callback_query:
            return update.callback_query.message
        return update.effective_message

    async def _send_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, **kwargs):
        """Send text for command and button updates without assuming update.message exists."""
        chat_id = update.effective_chat.id if update and update.effective_chat else None

        if update and update.callback_query:
            query = update.callback_query
            chat_id = chat_id or (query.from_user.id if query.from_user else None)

        if chat_id:
            try:
                return await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
            except TelegramError as exc:
                logger.error(f"Fallback send_message failed: {exc}")
                if kwargs.get("parse_mode"):
                    safe_kwargs = {key: value for key, value in kwargs.items() if key != "parse_mode"}
                    try:
                        return await context.bot.send_message(chat_id=chat_id, text=text, **safe_kwargs)
                    except TelegramError as retry_exc:
                        logger.error(f"Plain send_message retry failed: {retry_exc}")

        logger.warning("Could not send message because update has no reachable chat")
        return None

    def _ensure_user_settings(self, user_id: int) -> Dict:
        return self.user_settings.setdefault(user_id, DEFAULT_SETTINGS.copy())

    def _load_state(self):
        state = self.storage.load()
        self.user_settings = {
            int(user_id): settings
            for user_id, settings in (state.get('user_settings') or {}).items()
        }
        self.monitored_tokens = state.get('monitored_tokens') or {}
        self.alerts = state.get('alerts') or []
        self.paper_journal = state.get('paper_journal') or []
        if not self.paper_journal and self.alerts:
            self._seed_paper_journal_from_alerts()
        self.alert_cooldowns = {
            address: float(timestamp)
            for address, timestamp in (state.get('alert_cooldowns') or {}).items()
        }
        self.alert_snapshots = state.get('alert_snapshots') or {}
        self.last_scan_at = state.get('last_scan_at')
        self.last_scan_found = int(state.get('last_scan_found') or 0)
        self.last_scan_ready = int(state.get('last_scan_ready') or 0)
        self.last_daily_report_date = state.get('last_daily_report_date')
        self.last_api_health_alert_at = state.get('last_api_health_alert_at') or {}
        logger.info(
            "Loaded state: %s monitored tokens, %s alerts",
            len(self.monitored_tokens),
            len(self.alerts)
        )

    def _save_state(self):
        self.storage.save({
            'user_settings': self.user_settings,
            'monitored_tokens': self.monitored_tokens,
            'alerts': self.alerts[:50],
            'paper_journal': self.paper_journal[:200],
            'alert_cooldowns': self.alert_cooldowns,
            'alert_snapshots': self.alert_snapshots,
            'last_scan_at': self.last_scan_at,
            'last_scan_found': self.last_scan_found,
            'last_scan_ready': self.last_scan_ready,
            'last_daily_report_date': self.last_daily_report_date,
            'last_api_health_alert_at': self.last_api_health_alert_at,
            'api_health': self.api_client.health,
            'version': APP_VERSION
        })

    def _parse_time(self, value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    def _token_trade_price(self, token: Dict):
        for key in ('price', 'market_cap'):
            try:
                value = float(token.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        return 0

    def _record_paper_trade(self, address: str, token: Dict, alert_time: str, report_enabled: bool = True):
        entry = self._token_trade_price(token)
        if not entry:
            return
        trade_id = f"{address}:{alert_time}"
        if any(trade.get('id') == trade_id for trade in self.paper_journal):
            return
        self.paper_journal.insert(0, {
            'id': trade_id,
            'address': address,
            'symbol': token.get('symbol'),
            'name': token.get('name'),
            'entry_time': alert_time,
            'entry_price': entry,
            'paper_size': self.paper_trade_size,
            'current_price': entry,
            'current_pnl': 0,
            'pnl_1h': None,
            'pnl_6h': None,
            'status': 'open',
            'revival_score': token.get('revival_score'),
            'grade': token.get('signal_grade') or self._grade_token(token),
            'signal_reasons': token.get('signal_reasons') or [],
            'ath_market_cap': token.get('ath_market_cap'),
            'drop_from_ath': token.get('drop_from_ath'),
            'volume_24h': token.get('volume_24h'),
            'liquidity': token.get('liquidity'),
            'buys_24h': token.get('buys_24h'),
            'sells_24h': token.get('sells_24h'),
            'report_enabled': report_enabled,
            'pnl_1h_report_sent': False,
            'pnl_6h_report_sent': False,
            'url': token.get('url') or f"https://dexscreener.com/solana/{address}",
        })
        self.paper_journal = self.paper_journal[:200]

    def _seed_paper_journal_from_alerts(self):
        for alert in reversed(self.alerts):
            address = alert.get('address')
            alert_time = alert.get('alert_time')
            if address and alert_time:
                self._record_paper_trade(address, alert, alert_time, report_enabled=False)

    def _hydrate_paper_alert_snapshot(self):
        alert_by_id = {
            f"{alert.get('address')}:{alert.get('alert_time')}": alert
            for alert in self.alerts
            if alert.get('address') and alert.get('alert_time')
        }
        fields = [
            'signal_reasons',
            'ath_market_cap',
            'drop_from_ath',
            'volume_24h',
            'liquidity',
            'buys_24h',
            'sells_24h',
            'revival_score',
            'grade',
            'url',
        ]
        for trade in self.paper_journal:
            alert = alert_by_id.get(trade.get('id')) or self.monitored_tokens.get(trade.get('address')) or {}
            if not alert:
                continue
            trade.setdefault('paper_size', self.paper_trade_size)
            trade.setdefault('report_enabled', False)
            trade.setdefault('pnl_1h_report_sent', False)
            trade.setdefault('pnl_6h_report_sent', False)
            for field in fields:
                if not trade.get(field) and alert.get(field) is not None:
                    if field == 'grade':
                        trade[field] = alert.get('signal_grade') or self._grade_token(alert)
                    else:
                        trade[field] = alert.get(field)

    def _update_paper_journal(self):
        self._hydrate_paper_alert_snapshot()
        now_ts = time.time()
        for trade in self.paper_journal:
            token = self.monitored_tokens.get(trade.get('address')) or {}
            current = self._token_trade_price(token)
            entry = float(trade.get('entry_price') or 0)
            if current and entry:
                pnl = ((current / entry) - 1) * 100
                trade['current_price'] = current
                trade['current_pnl'] = round(pnl, 2)

            entry_ts = self._parse_time(trade.get('entry_time'))
            if not entry_ts or not entry:
                continue
            elapsed = now_ts - entry_ts
            if elapsed >= 3600 and trade.get('pnl_1h') is None:
                trade['pnl_1h'] = trade.get('current_pnl')
            if elapsed >= 6 * 3600 and trade.get('pnl_6h') is None:
                trade['pnl_6h'] = trade.get('current_pnl')
                trade['status'] = 'closed_6h'

    def _format_pnl(self, value) -> str:
        if value is None:
            return "waiting"
        try:
            value = float(value)
        except (TypeError, ValueError):
            return "waiting"
        return f"{value:+.1f}%"

    def _format_entry_price(self, value) -> str:
        try:
            value = float(value or 0)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            return "limited"
        if value < 0.01:
            return f"${value:.8f}"
        return self._format_money(value)

    def _paper_summary(self) -> Dict:
        positions = self.paper_journal
        live_pnl = sum(float(trade.get('current_pnl') or 0) for trade in positions)
        live_pnl_usd = sum(
            self.api_client._to_float(trade.get('paper_size'), self.paper_trade_size)
            * float(trade.get('current_pnl') or 0) / 100
            for trade in positions
        )
        closed_1h = [trade for trade in positions if trade.get('pnl_1h') is not None]
        wins_1h = sum(1 for trade in closed_1h if float(trade.get('pnl_1h') or 0) > 0)
        avg_1h = sum(float(trade.get('pnl_1h') or 0) for trade in closed_1h) / len(closed_1h) if closed_1h else 0
        return {
            'count': len(positions),
            'open': sum(1 for trade in positions if trade.get('status') != 'closed_6h'),
            'live_pnl': live_pnl,
            'live_pnl_usd': live_pnl_usd,
            'balance': self.paper_balance + live_pnl_usd,
            'closed_1h': len(closed_1h),
            'win_rate_1h': wins_1h / len(closed_1h) * 100 if closed_1h else 0,
            'avg_1h': avg_1h,
        }

    def _paper_pnl_usd(self, trade: Dict, key: str = 'current_pnl') -> float:
        size = self.api_client._to_float(trade.get('paper_size'), self.paper_trade_size)
        pnl = self.api_client._to_float(trade.get(key), 0)
        return size * pnl / 100

    def _paper_filter_leaderboard(self) -> list[Dict]:
        filters = [
            ("Grade A/A+", lambda t: t.get('grade') in {'A', 'A+'}),
            ("Liquidity $5K+", lambda t: self.api_client._to_float(t.get('liquidity'), 0) >= 5_000),
            ("Volume $50K+", lambda t: self.api_client._to_float(t.get('volume_24h'), 0) >= 50_000),
            ("Buyers dominate", lambda t: self.api_client._to_float(t.get('buys_24h'), 0) >= self.api_client._to_float(t.get('sells_24h'), 0)),
            ("ATH $100K+ drop 70%+", lambda t: self.api_client._to_float(t.get('ath_market_cap'), 0) >= 100_000 and self.api_client._to_float(t.get('drop_from_ath'), 0) >= 70),
        ]
        rows = []
        for label, fn in filters:
            trades = [trade for trade in self.paper_journal if trade.get('pnl_1h') is not None and fn(trade)]
            if not trades:
                continue
            avg = sum(self.api_client._to_float(trade.get('pnl_1h'), 0) for trade in trades) / len(trades)
            wins = sum(1 for trade in trades if self.api_client._to_float(trade.get('pnl_1h'), 0) > 0)
            usd = sum(self._paper_pnl_usd(trade, 'pnl_1h') for trade in trades)
            rows.append({
                'label': label,
                'count': len(trades),
                'avg_1h': avg,
                'win_rate': wins / len(trades) * 100,
                'pnl_usd': usd,
            })
        return sorted(rows, key=lambda row: (row['avg_1h'], row['win_rate'], row['count']), reverse=True)

    def _paper_recommendation(self) -> str:
        leaderboard = self._paper_filter_leaderboard()
        if not leaderboard:
            return "Need more completed 1h paper trades."
        best = leaderboard[0]
        label = "Best historical filter" if best['avg_1h'] > 0 else "Least bad historical filter"
        return (
            f"{label}: {best['label']} "
            f"({best['avg_1h']:+.1f}% avg 1h, {best['win_rate']:.0f}% win, {best['count']} trades)."
        )

    def _paper_top_rows(self, limit: int = 5):
        completed = [trade for trade in self.paper_journal if trade.get('pnl_1h') is not None]
        best = sorted(completed, key=lambda trade: self.api_client._to_float(trade.get('pnl_1h'), 0), reverse=True)[:limit]
        worst = sorted(completed, key=lambda trade: self.api_client._to_float(trade.get('pnl_1h'), 0))[:limit]
        return best, worst

    def _token_risk(self, token: Dict):
        risk = 0
        reasons = []
        liquidity = self.api_client._to_float(token.get('liquidity'), 0)
        volume_24h = self.api_client._to_float(token.get('volume_24h'), 0)
        buys = self.api_client._to_float(token.get('buys_24h'), 0)
        sells = self.api_client._to_float(token.get('sells_24h'), 0)
        price_h1 = self.api_client._to_float(token.get('price_change_h1'), 0)
        drop = self.api_client._to_float(token.get('drop_from_ath'), 0)
        whale = self.api_client._to_float(token.get('largest_whale_percent'), 0)
        if liquidity < 2_500:
            risk += 28
            reasons.append("low liquidity")
        elif liquidity < 5_000:
            risk += 16
            reasons.append("thin liquidity")
        if volume_24h < 5_000:
            risk += 22
            reasons.append("weak volume")
        if sells > buys * 1.35 and sells > 25:
            risk += 22
            reasons.append("sells dominate")
        if price_h1 < -20:
            risk += 16
            reasons.append("1h dump")
        if drop < 70:
            risk += 10
            reasons.append("drop not deep enough")
        if whale >= 25:
            risk += 24
            reasons.append("whale risk")
        return min(100, round(risk)), reasons[:4]

    def _paper_trade_line(self, trade: Dict, index: int) -> str:
        symbol = trade.get('symbol') or '???'
        grade = trade.get('grade') or 'C'
        score = self.api_client._to_float(trade.get('revival_score'), 0)
        entry_price = self.api_client._to_float(trade.get('entry_price'), 0)
        paper_size = self.api_client._to_float(trade.get('paper_size'), self.paper_trade_size)
        current = self._format_pnl(trade.get('current_pnl'))
        pnl_1h = self._format_pnl(trade.get('pnl_1h'))
        pnl_6h = self._format_pnl(trade.get('pnl_6h'))
        status = trade.get('status') or 'open'
        entry_time = trade.get('entry_time') or 'unknown'
        reasons = ", ".join((trade.get('signal_reasons') or [])[:3]) or "alert snapshot"
        buys = self.api_client._to_float(trade.get('buys_24h'), 0)
        sells = self.api_client._to_float(trade.get('sells_24h'), 0)
        return (
            f"{index}. {symbol} [{grade}] score {score:.0f}\n"
            f"   Alert: {reasons}\n"
            f"   Size: {self._format_money(paper_size)} | Entry: {self._format_entry_price(entry_price)}\n"
            f"   ATH: {self._format_money(trade.get('ath_market_cap'))} | Drop: {self._format_percent(trade.get('drop_from_ath'))}\n"
            f"   Vol: {self._format_money(trade.get('volume_24h'))} | Liq: {self._format_money(trade.get('liquidity'))} | B/S: {buys:.0f}/{sells:.0f}\n"
            f"   Now: {current} | 1h: {pnl_1h} | 6h: {pnl_6h}\n"
            f"   Status: {status} | Time: {entry_time}"
        )

    def _render_paper_pnl_card(self, trade: Dict, horizon: str):
        safe_id = "".join(ch for ch in str(trade.get('id') or trade.get('address') or 'paper') if ch.isalnum())[:64]
        output_path = CHART_DIR / f"paper_{safe_id}_{horizon}.png"
        return render_pnl_card(
            trade,
            self.api_client._to_float(trade.get('paper_size'), self.paper_trade_size),
            horizon,
            str(output_path)
        )

    def _paper_report_caption(self, trade: Dict, horizon: str) -> str:
        pnl = self.api_client._to_float(trade.get(f'pnl_{horizon}'), 0)
        paper_size = self.api_client._to_float(trade.get('paper_size'), self.paper_trade_size)
        pnl_usd = paper_size * pnl / 100
        return (
            f"📒 Paper PnL {horizon.upper()}\n\n"
            f"{trade.get('symbol', '???')} [{trade.get('grade', 'C')}]\n"
            f"Virtual entry: {self._format_money(paper_size)}\n"
            f"Result: {pnl:+.1f}% ({pnl_usd:+.2f} USD)\n"
            f"Entry price: {self._format_entry_price(trade.get('entry_price'))}\n"
            f"ATH: {self._format_money(trade.get('ath_market_cap'))} | Drop: {self._format_percent(trade.get('drop_from_ath'))}\n\n"
            "Simulation only. Not financial advice."
        )

    def _render_daily_paper_card(self):
        self._update_paper_journal()
        summary = self._paper_summary()
        best, worst = self._paper_top_rows(limit=3)
        output_path = CHART_DIR / "daily_paper_report.png"
        return render_daily_paper_card(summary, best, worst, self._paper_recommendation(), str(output_path))

    async def _send_paper_reports_if_due(self, app: Application):
        reports = []
        for trade in self.paper_journal:
            if not trade.get('report_enabled'):
                continue
            if trade.get('pnl_1h') is not None and not trade.get('pnl_1h_report_sent'):
                reports.append((trade, '1h'))
                trade['pnl_1h_report_sent'] = True
            if trade.get('pnl_6h') is not None and not trade.get('pnl_6h_report_sent'):
                reports.append((trade, '6h'))
                trade['pnl_6h_report_sent'] = True

        for trade, horizon in reports[:10]:
            card_path = self._render_paper_pnl_card(trade, horizon)
            caption = self._paper_report_caption(trade, horizon)
            for user_id, settings in self.user_settings.items():
                if not settings.get('notification_enabled', True):
                    continue
                try:
                    if card_path:
                        with card_path.open("rb") as handle:
                            await app.bot.send_photo(chat_id=user_id, photo=handle, caption=caption)
                    else:
                        await app.bot.send_message(chat_id=user_id, text=caption)
                except Exception as exc:
                    logger.error(f"Paper report failed for user {user_id}: {exc}")

    async def _send_api_health_alerts_if_due(self, app: Application):
        now = time.time()
        degraded = [
            (source, item)
            for source, item in self.api_client.health.items()
            if item.get('ok') is False
        ]
        if not degraded:
            return
        last_sent = float(self.last_api_health_alert_at.get('__digest__') or 0)
        if now - last_sent < int(os.getenv('API_HEALTH_DIGEST_COOLDOWN', '21600')):
            return
        lines = ["⚠️ API health summary\n"]
        for source, item in degraded[:8]:
            paused = item.get('paused_until') or 'not paused'
            error = item.get('last_error') or 'unknown'
            lines.append(
                f"• {source}: {item.get('errors', 0)} errors; {error}; paused until {paused}"
            )
        lines.append("\nBot will keep using cached/free fallback data where possible.")
        message = "\n".join(lines)
        for user_id, settings in self.user_settings.items():
            if not settings.get('notification_enabled', True):
                continue
            try:
                await app.bot.send_message(chat_id=user_id, text=message)
            except Exception as exc:
                logger.error(f"API health alert failed for user {user_id}: {exc}")
        self.last_api_health_alert_at['__digest__'] = now

    async def _process_dashboard_actions(self, app: Application):
        state = self.storage.load()
        actions = state.get('dashboard_actions') or []
        if not actions:
            return
        state['dashboard_actions'] = []
        self.storage.save(state)
        for action in actions[:10]:
            kind = action.get('type')
            if kind == 'force_scan':
                candidates = await self.api_client.scan_for_revival_candidates()
                for token in candidates:
                    address = token.get('address')
                    if address and address not in self.monitored_tokens:
                        self.monitored_tokens[address] = token
                self.last_scan_at = datetime.utcnow().isoformat()
                self.last_scan_found = len(candidates)
                self.last_scan_ready = sum(1 for token in candidates if token.get('alert_ready'))
            elif kind == 'test_alert':
                sample = next(iter(self.monitored_tokens.values()), None)
                if sample:
                    await self._send_candidate_alert(app, sample.get('address', 'test'), sample, force=True)
            elif kind == 'set_paper_size':
                size = self.api_client._to_float(action.get('value'), 0)
                if size > 0:
                    self.paper_trade_size = size
                    self._update_env_value("PAPER_TRADE_SIZE", str(int(size) if size.is_integer() else size))
            elif kind == 'mute_token':
                address = action.get('address')
                if address:
                    self.monitored_tokens.pop(address, None)
        self._save_state()

    async def _send_paper_page(self, update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 1):
        self._update_paper_journal()
        self._save_state()

        if not self.paper_journal:
            await self._send_text(
                update,
                context,
                "📒 Paper Journal\n\n"
                "Пока нет виртуальных сделок. Они появятся автоматически после новых алертов."
            )
            return

        per_page = 4
        total_pages = max(1, (len(self.paper_journal) + per_page - 1) // per_page)
        page = min(max(page, 1), total_pages)
        start = (page - 1) * per_page
        rows = self.paper_journal[start:start + per_page]
        summary = self._paper_summary()

        message_text = (
            f"📒 Paper Journal — page {page}/{total_pages}\n\n"
            f"Trades: {summary['count']} total, {summary['open']} open\n"
            f"Paper equity: {self._format_money(summary['balance'])} ({summary['live_pnl_usd']:+.2f} USD)\n"
            f"Live PnL sum: {self._format_pnl(summary['live_pnl'])}\n"
            f"1h win rate: {summary['win_rate_1h']:.1f}% / {summary['closed_1h']} trades\n"
            f"Avg 1h PnL: {self._format_pnl(summary['avg_1h'])}\n\n"
            f"Recommendation: {self._paper_recommendation()}\n\n"
            + "\n\n".join(
                self._paper_trade_line(trade, start + offset + 1)
                for offset, trade in enumerate(rows)
            )
        )

        keyboard_rows = []
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"paper_page:{page - 1}"))
        nav.append(InlineKeyboardButton("🔄 Refresh", callback_data=f"paper_page:{page}"))
        if page < total_pages:
            nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"paper_page:{page + 1}"))
        keyboard_rows.append(nav)
        keyboard_rows.append([
            InlineKeyboardButton("🔔 Alerts", callback_data="alerts"),
            InlineKeyboardButton("🏆 Top", callback_data="top_paper")
        ])

        await self._send_text(
            update,
            context,
            message_text,
            reply_markup=InlineKeyboardMarkup(keyboard_rows),
            disable_web_page_preview=True
        )

    async def _send_paper_token_detail(self, update: Update, context: ContextTypes.DEFAULT_TYPE, address: str):
        self._update_paper_journal()
        matches = [trade for trade in self.paper_journal if trade.get('address') == address]
        if not matches:
            await self._send_text(update, context, "Paper trade not found yet. Try /paper.")
            return
        trade = matches[0]
        message_text = "📒 Paper Details\n\n" + self._paper_trade_line(trade, 1)
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📈 Chart", url=trade.get('url') or f"https://dexscreener.com/solana/{address}"),
                InlineKeyboardButton("💰 Buy", url=f"https://pump.fun/{address}")
            ],
            [
                InlineKeyboardButton("📒 Journal", callback_data="paper"),
                InlineKeyboardButton("🏆 Top", callback_data="top_paper")
            ]
        ])
        await self._send_text(update, context, message_text, reply_markup=keyboard, disable_web_page_preview=True)

    async def top_paper(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        self._update_paper_journal()
        best, worst = self._paper_top_rows()
        leaderboard = self._paper_filter_leaderboard()[:5]
        lines = ["🏆 Top Paper\n"]
        if best:
            lines.append("Best 1h:")
            for idx, trade in enumerate(best, 1):
                lines.append(
                    f"{idx}. {trade.get('symbol', '???')} {self._format_pnl(trade.get('pnl_1h'))} "
                    f"({self._paper_pnl_usd(trade, 'pnl_1h'):+.2f} USD)"
                )
        if worst:
            lines.append("\nWorst 1h:")
            for idx, trade in enumerate(worst, 1):
                lines.append(
                    f"{idx}. {trade.get('symbol', '???')} {self._format_pnl(trade.get('pnl_1h'))} "
                    f"({self._paper_pnl_usd(trade, 'pnl_1h'):+.2f} USD)"
                )
        if leaderboard:
            lines.append("\nFilter leaderboard:")
            for row in leaderboard:
                lines.append(
                    f"• {row['label']}: {row['avg_1h']:+.1f}% avg, "
                    f"{row['win_rate']:.0f}% win, {row['count']} trades"
                )
        else:
            lines.append("\nNeed more completed 1h paper trades.")

        await self._send_text(
            update,
            context,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📒 Paper", callback_data="paper")]])
        )

    def _alert_signal_improved(self, address: str, token: Dict) -> bool:
        previous = self.alert_snapshots.get(address) or {}
        if not previous:
            return True

        score = float(token.get('revival_score') or 0)
        prev_score = float(previous.get('revival_score') or 0)
        volume = float(token.get('volume_24h') or 0)
        prev_volume = float(previous.get('volume_24h') or 0)
        price_h1 = float(token.get('price_change_h1') or 0)
        prev_price_h1 = float(previous.get('price_change_h1') or 0)
        buys = float(token.get('buys_24h') or 0)
        sells = max(float(token.get('sells_24h') or 0), 1)
        prev_buys = float(previous.get('buys_24h') or 0)
        prev_sells = max(float(previous.get('sells_24h') or 0), 1)

        return (
            score >= prev_score + 8
            or volume >= prev_volume * 1.6
            or price_h1 >= prev_price_h1 + 12
            or (buys / sells) >= (prev_buys / prev_sells) + 0.35
        )

    def _update_env_value(self, key: str, value: str):
        env_path = PROJECT_DIR / ".env"
        if not env_path.exists():
            return

        lines = env_path.read_text().splitlines()
        updated = False
        next_lines = []
        for line in lines:
            if line.startswith(f"{key}="):
                next_lines.append(f"{key}={value}")
                updated = True
            else:
                next_lines.append(line)
        if not updated:
            next_lines.append(f"{key}={value}")
        env_path.write_text("\n".join(next_lines) + "\n")

    def _token_status(self, token: Dict) -> str:
        return "alert-ready" if self.api_client.has_confirmed_ath_revival(token) else "watching"

    def _grade_token(self, token: Dict) -> str:
        grade = token.get('signal_grade')
        if not grade:
            grade = self.api_client.signal_grade(token)
            token['signal_grade'] = grade
        return grade

    def _token_address_from_args(self, context: ContextTypes.DEFAULT_TYPE) -> str:
        return (context.args[0].strip() if context.args else "")

    def _find_token(self, address_or_symbol: str):
        needle = (address_or_symbol or "").strip().lower()
        if not needle:
            return None, None
        for address, token in self.monitored_tokens.items():
            if address.lower() == needle:
                return address, token
            if token.get('symbol', '').lower() == needle:
                return address, token
            if token.get('name', '').lower() == needle:
                return address, token
        return None, None

    def _not_ready_reasons(self, token: Dict) -> list[str]:
        reasons = []
        buys = self.api_client._to_float(token.get('buys_24h'), 0)
        sells = self.api_client._to_float(token.get('sells_24h'), 0)
        buy_sell_ratio = self.api_client._to_float(token.get('buy_sell_ratio'), 0)
        if not buy_sell_ratio and sells > 0:
            buy_sell_ratio = buys / sells

        if token.get('ath_available') is not True:
            reasons.append(f"ATH not confirmed: {token.get('ath_error') or 'waiting for Codex data'}")
        elif self.api_client._to_float(token.get('ath_market_cap'), 0) < self.api_client.min_ath_market_cap:
            reasons.append(f"ATH MC below ${self.api_client.min_ath_market_cap:,.0f}")
        if self.api_client._to_float(token.get('drop_from_ath'), 0) < self.api_client.min_drop_from_ath:
            reasons.append(f"Drop below {self.api_client.min_drop_from_ath:.0f}%")
        if self.api_client._to_float(token.get('volume_24h'), 0) < self.api_client.min_volume_24h:
            reasons.append(f"Volume below ${self.api_client.min_volume_24h:,.0f}")
        if buy_sell_ratio < self.api_client.min_buy_sell_ratio:
            reasons.append(f"Buy/sell ratio below {self.api_client.min_buy_sell_ratio:.2f}")
        if self.api_client._to_float(token.get('liquidity'), 0) < self.api_client.min_liquidity:
            reasons.append(f"Liquidity below ${self.api_client.min_liquidity:,.0f}")
        if buys <= sells:
            reasons.append("Buys are not stronger than sells")
        if token.get('dex_paid') is not True:
            reasons.append("DEX paid not confirmed")
        if reasons:
            return reasons

        signal_reasons = token.get('signal_reasons') or []
        positive = list(signal_reasons[:5])
        if self.api_client._to_float(token.get('ath_market_cap'), 0) >= self.api_client.min_ath_market_cap:
            positive.append(f"ATH confirmed above ${self.api_client.min_ath_market_cap:,.0f}")
        if self.api_client._to_float(token.get('drop_from_ath'), 0) >= self.api_client.min_drop_from_ath:
            positive.append(f"Drop confirmed above {self.api_client.min_drop_from_ath:.0f}%")
        if buys > sells:
            positive.append("Buyers are stronger than sellers")
        return positive[:6] or ["All alert filters passed"]

    def _build_why_message(self, address: str, token: Dict) -> str:
        reasons = "\n".join(f"- {reason}" for reason in self._not_ready_reasons(token))
        buys = self.api_client._to_float(token.get('buys_24h'), 0)
        sells = self.api_client._to_float(token.get('sells_24h'), 0)
        ratio = buys / sells if sells > 0 else (buys if buys > 0 else 0)
        return (
            f"🔎 {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n\n"
            f"Status: {self._token_status(token)}\n"
            f"Grade: {self._grade_token(token)}\n"
            f"Score: {self.api_client._to_float(token.get('revival_score'), 0):.0f}/100\n\n"
            f"ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
            f"Drop from ATH: {self._format_percent(token.get('drop_from_ath'))}\n"
            f"Volume 24h: {self._format_money(token.get('volume_24h'))}\n"
            f"Liquidity: {self._format_money(token.get('liquidity'))}\n"
            f"Buys/Sells: {buys:.0f}/{sells:.0f} ({ratio:.2f}x)\n"
            f"DEX paid: {'yes' if token.get('dex_paid') is True else 'not confirmed'}\n\n"
            f"Why:\n{reasons}\n\n"
            f"Address: {address}"
        )

    async def _download_chart_image(self, address: str, url: str):
        if not url:
            return None

        await self.api_client._ensure_session()
        safe_address = ''.join(ch for ch in address if ch.isalnum())[:48] or "chart"
        chart_path = CHART_DIR / f"{safe_address}.png"

        try:
            async with self.api_client.session.get(
                url,
                headers=self.api_client.headers,
                timeout=self.api_client.session_timeout
            ) as response:
                if response.status != 200:
                    logger.error("Chart image download failed for %s: %s", address, response.status)
                    if "quickchart.io/chart" in url:
                        return await self._download_quickchart_via_post(address, url, chart_path)
                    return None

                content_type = response.headers.get("Content-Type", "")
                data = await response.read()
                if not data or len(data) < 500:
                    logger.error("Chart image download returned empty/small payload for %s", address)
                    return None
                if "image" not in content_type and not data.startswith(b"\x89PNG"):
                    logger.error("Chart image download returned non-image content for %s: %s", address, content_type)
                    return None

                chart_path.write_bytes(data)
                return chart_path
        except Exception as exc:
            logger.error("Chart image download error for %s: %s", address, exc)
            if "quickchart.io/chart" in url:
                return await self._download_quickchart_via_post(address, url, chart_path)
            return None

    async def _download_quickchart_via_post(self, address: str, url: str, chart_path: Path):
        try:
            parsed = urllib.parse.urlparse(url)
            params = urllib.parse.parse_qs(parsed.query)
            encoded_config = (params.get("c") or [""])[0]
            if not encoded_config:
                return None

            config = json.loads(urllib.parse.unquote(encoded_config))
            payload = {
                "chart": config,
                "width": 900,
                "height": 500,
                "backgroundColor": "white",
                "format": "png"
            }
            async with self.api_client.session.post(
                "https://quickchart.io/chart",
                json=payload,
                headers={**self.api_client.headers, "Content-Type": "application/json"},
                timeout=self.api_client.session_timeout
            ) as response:
                if response.status != 200:
                    logger.error("QuickChart POST failed for %s: %s", address, response.status)
                    return None
                data = await response.read()
                if not data or len(data) < 500:
                    logger.error("QuickChart POST returned empty/small payload for %s", address)
                    return None
                chart_path.write_bytes(data)
                return chart_path
        except Exception as exc:
            logger.error("QuickChart POST error for %s: %s", address, exc)
            return None

    def _render_local_candlestick_chart(self, address: str, token: Dict):
        ohlcv = token.get('chart_ohlcv') or []
        if not ohlcv:
            return None
        safe_address = ''.join(ch for ch in address if ch.isalnum())[:48] or "chart"
        output_path = CHART_DIR / f"{safe_address}_candles.png"
        return render_candlestick_chart(token, ohlcv, str(output_path))

    def _current_dashboard_url(self) -> str:
        env_path = PROJECT_DIR / ".env"
        if env_path.exists():
            for line in env_path.read_text(errors="ignore").splitlines():
                if line.startswith("DASHBOARD_URL="):
                    self.dashboard_url = line.split("=", 1)[1].strip()
                    break
        return (self.dashboard_url or "").strip()

    def _dashboard_button(self):
        url = self._current_dashboard_url()
        if not url:
            return InlineKeyboardButton("📊 Dashboard", callback_data="status")
        if url.startswith("https://"):
            return InlineKeyboardButton("📊 Dashboard", web_app=WebAppInfo(url=url))
        return InlineKeyboardButton("📊 Dashboard", url=url)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Send welcome message with main menu"""
        user = self._get_user(update)
        user_id = user.id
        username = user.username or "there"
        settings = self._ensure_user_settings(user_id)
        self._save_state()

        welcome_message = (
            f"🎉 *Welcome to Revival Detector, @{username}! 🎉*\n\n"
            f"`{APP_VERSION}`\n\n"
            "This bot monitors dead pump.fun tokens and detects when they come back to life! 🧟‍♂️💰\n\n"
            "🔍 *Current Settings:*\n"
            f"• Min peak: ${settings['min_peak']/1000}K+\n"
            f"• Min drop: {settings['min_drop']}%+\n"
            f"• Min holders: {settings['min_holders']}+\n"
            f"• Max whale: {settings['max_whale']}%-\n"
            f"• DEX paid only: {'✅' if settings['dex_paid_only'] else '❌'}\n\n"
            "📊 *Stats:*\n"
            f"• Monitoring: {len(self.monitored_tokens)} tokens\n"
            f"• Alerts sent: 0\n\n"
            "🎯 *Commands:*\n"
            "/settings - Adjust detection parameters\n"
            "/scan - Scan for revival candidates now\n"
            "/token <address> - Full token card\n"
            "/dashboard - Open live dashboard\n"
            "/brief - Voice-style daily brief\n"
            "/status - Bot health and counters\n"
            "/ready - Alert-ready tokens only\n"
            "/watchlist - All monitored tokens\n"
            "/export - Export watchlist CSV\n"
            "/why <address> - Explain why token is not ready\n"
            "/chart <address> - Show chart and buy buttons\n"
            "/monitor - View monitored tokens\n"
            "/alerts - View recent alerts\n"
            "/paper - Paper trading journal\n"
            "/paper 2 - Open journal page 2\n"
            "/top_paper - Best/worst paper trades\n"
            "/errors - Recent warnings/errors\n"
            "/test_alert - Send test alert\n"
            "/daily_report - Show daily report now\n"
            "/set_min_drop 80 - Update drop filter\n"
            "/set_min_volume 50000 - Update volume filter\n"
            "/set_buy_ratio 1.3 - Update buy/sell filter\n"
            "/set_cooldown 3600 - Update alert cooldown\n"
            "/set_paper_size 1000 - Update virtual trade size\n"
            "/set_paper_balance 10000 - Update virtual deposit\n"
            "/help - Show help information"
        )

        # Create main menu keyboard
        keyboard = [
            [
                InlineKeyboardButton("🔧 Settings", callback_data="settings"),
                self._dashboard_button()
            ],
            [
                InlineKeyboardButton("📊 Monitored", callback_data="monitored"),
                InlineKeyboardButton("🎙 Brief", callback_data="brief")
            ],
            [
                InlineKeyboardButton("✅ Ready", callback_data="ready"),
                InlineKeyboardButton("📡 Status", callback_data="status")
            ],
            [
                InlineKeyboardButton("🔔 Alerts", callback_data="alerts"),
                InlineKeyboardButton("📒 Paper", callback_data="paper")
            ],
            [
                InlineKeyboardButton("💡 Help", callback_data="help")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await self._send_text(
            update,
            context,
            welcome_message,
            reply_markup=reply_markup
        )

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Send help information"""
        help_message = (
            "📖 *Revival Detector - Help* 📖\n\n"
            "🔹 *How it works:*\n"
            "1. Bot scans pump.fun for tokens that had $100K+ peak\n"
            "2. Filters tokens that dropped 70%+ from ATH\n"
            "3. Monitors trading volume and buyer/seller ratio\n"
            "4. Alerts when revival pattern detected (volume ↑, more buyers than sellers)\n\n"
            "🔹 *Commands:*\n"
            "/start - Show main menu\n"
            "/settings - Configure detection parameters\n"
            "/scan - Scan for revival candidates now\n"
            "/token <address> - Full token card\n"
            "/dashboard - Open live dashboard\n"
            "/brief - Voice-style daily brief\n"
            "/status - Bot health and counters\n"
            "/ready - Show only alert-ready tokens\n"
            "/watchlist - Show all monitored tokens\n"
            "/export - Export watchlist CSV\n"
            "/why <address> - Explain why token is not alert-ready\n"
            "/chart <address> - Show chart and buy buttons\n"
            "/monitor - View currently monitored tokens\n"
            "/alerts - View recent alerts\n"
            "/paper - Paper trading journal\n"
            "/paper 2 - Open journal page 2\n"
            "/top_paper - Best/worst paper trades\n"
            "/errors - Show recent warnings/errors\n"
            "/test_alert - Send a test alert with chart\n"
            "/daily_report - Show report now\n"
            "/set_min_drop 80 - Update drop filter\n"
            "/set_min_volume 50000 - Update volume filter\n"
            "/set_buy_ratio 1.3 - Update buy/sell filter\n"
            "/set_cooldown 3600 - Update alert cooldown\n"
            "/set_paper_size 1000 - Update virtual trade size\n"
            "/set_paper_balance 10000 - Update virtual deposit\n"
            "/help - Show this help message\n\n"
            "🔹 *Filters applied:*\n"
            "• Only DEX paid tokens (configurable)\n"
            "• Minimum 200 holders\n"
            "• No whales with 25%+ supply\n"
            "• Volume and price action analysis\n\n"
            "💡 *Tips:*\n"
            "• Adjust settings to match your risk tolerance\n"
            "• Enable notifications for instant alerts\n"
            "• Always DYOR before investing!"
        )

        await self._send_text(
            update,
            context,
            help_message,
            disable_web_page_preview=True
        )

    async def version(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show the running code version."""
        await self._send_text(update, context, f"Running `{APP_VERSION}`", parse_mode="Markdown")

    async def scan(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Run a manual scan and add any candidates to monitoring."""
        await self._send_text(update, context, "🔎 Scanning for revival candidates...")

        try:
            candidates = await self.api_client.scan_for_revival_candidates()
        except Exception as exc:
            logger.error(f"Manual scan failed: {exc}", exc_info=True)
            await self._send_text(
                update,
                context,
                "⚠️ Scan failed. Check the terminal logs for API connection details."
            )
            return

        added = 0
        skipped = 0
        for token in candidates:
            if len(self.monitored_tokens) >= self.max_monitored_tokens:
                break

            address = token.get('address')
            if not address:
                skipped += 1
                continue

            if address not in self.monitored_tokens:
                self.monitored_tokens[address] = token
                added += 1

        self.last_scan_at = datetime.utcnow().isoformat()
        self.last_scan_found = len(candidates)
        self.last_scan_ready = sum(1 for token in candidates if token.get('alert_ready'))
        self._save_state()

        if not candidates:
            await self._send_text(
                update,
                context,
                "No monitoring candidates found right now. The API sources may also be unavailable."
            )
            return

        alert_ready = self.last_scan_ready
        preview = ""
        for token in candidates[:5]:
            reasons = ', '.join(token.get('signal_reasons', [])[:4]) or 'active token'
            address = token.get('address', '')
            status = "alert-ready" if token.get('alert_ready') else "watching, ATH not confirmed yet"
            preview += (
                f"\n• {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n"
                f"  Status: {status}\n"
                f"  Score: {token.get('revival_score', 0):.0f}/100\n"
                f"  Reasons: {reasons}\n"
                f"  ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
                f"  Drop from ATH: {self._format_percent(token.get('drop_from_ath'))}\n"
                f"  Holders: {self._format_count(token.get('holders'))}\n"
                f"  Largest whale: {self._format_percent(token.get('whale_percent'))}\n"
                f"  Volume 24h: ${token.get('volume_24h', 0):,.0f}\n"
                f"  Liquidity: ${token.get('liquidity', 0):,.0f}\n"
                f"  Buys/Sells: {token.get('buys_24h', 0):.0f}/{token.get('sells_24h', 0):.0f}\n"
                f"  Chart: {token.get('url', '')}\n"
                f"  Buy: https://pump.fun/{address}\n"
            )

        await self._send_text(
            update,
            context,
            (
                "✅ Scan complete.\n\n"
                f"Found for monitoring: {len(candidates)}\n"
                f"Alert-ready now: {alert_ready}\n"
                f"Added to monitoring: {added}\n"
                f"Already monitored: {len(candidates) - added - skipped}\n"
                f"Skipped without address: {skipped}\n"
                f"Total monitored: {len(self.monitored_tokens)}\n"
                f"{preview}"
            ),
            disable_web_page_preview=True
        )

    async def chart(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show chart and buy buttons for a token address."""
        if not context.args:
            await self._send_text(update, context, "Use: /chart <token_address>")
            return

        address = context.args[0].strip()
        chart_url = f"https://dexscreener.com/solana/{address}"
        buy_url = f"https://pump.fun/{address}"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📈 Chart", url=chart_url)],
            [InlineKeyboardButton("💰 Buy", url=buy_url)]
        ])
        await self._send_text(
            update,
            context,
            f"📈 Chart and buy links for:\n`{address}`",
            parse_mode="Markdown",
            reply_markup=keyboard,
            disable_web_page_preview=True
        )

    async def token_detail(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        token_id = self._token_address_from_args(context)
        if not token_id:
            await self._send_text(update, context, "Use: /token <address_or_symbol>")
            return

        address, token = self._find_token(token_id)
        if not token:
            address = token_id
            token = await self.api_client.fetch_token_details(address) or {}
            if token:
                token.update(await self.api_client.fetch_dex_paid_status(address))
                score, reasons, gaps = self.api_client._score_revival_candidate(token)
                token.update({
                    'revival_score': score,
                    'signal_reasons': reasons,
                    'data_gaps': gaps,
                })
                if self.api_client._meets_basic_revival_criteria(token):
                    token.update(await self.api_client.fetch_ath_data(token))
                    token['alert_ready'] = self.api_client.has_confirmed_ath_revival(token)
                    token['signal_grade'] = self.api_client.signal_grade(token)
                    self.monitored_tokens[address] = token
                    self._save_state()

        if not token:
            await self._send_text(update, context, "Token not found from APIs.")
            return

        if not token.get('ath_available') and not token.get('ath_error'):
            token.update(await self.api_client.fetch_ath_data(token))
            token['alert_ready'] = self.api_client.has_confirmed_ath_revival(token)
            token['signal_grade'] = self.api_client.signal_grade(token)
            self._save_state()

        reasons = ', '.join(token.get('signal_reasons', [])[:5]) or 'none'
        not_ready = "; ".join(self._not_ready_reasons(token))
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Chart", url=token.get('url') or f"https://dexscreener.com/solana/{address}"),
                InlineKeyboardButton("Buy", url=f"https://pump.fun/{address}")
            ]
        ])
        message = (
            f"Token: {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n"
            f"Address: {address}\n\n"
            f"Status: {self._token_status(token)}\n"
            f"Grade: {self._grade_token(token)}\n"
            f"Score: {token.get('revival_score', 0):.0f}/100\n"
            f"Reasons: {reasons}\n\n"
            f"Price: ${token.get('price', 0):,.8f}\n"
            f"ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
            f"Drop: {self._format_percent(token.get('drop_from_ath'))}\n"
            f"Volume 24h: {self._format_money(token.get('volume_24h'))}\n"
            f"Liquidity: {self._format_money(token.get('liquidity'))}\n"
            f"Buys/Sells: {token.get('buys_24h', 0):.0f}/{token.get('sells_24h', 0):.0f}\n"
            f"Buy ratio: {token.get('buy_sell_ratio', 0):.2f}\n\n"
            f"Why: {not_ready}"
        )
        await self._send_text(update, context, message, reply_markup=keyboard, disable_web_page_preview=True)

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        ready_count = sum(1 for token in self.monitored_tokens.values() if self.api_client.has_confirmed_ath_revival(token))
        uptime_seconds = int((datetime.utcnow() - self.started_at).total_seconds())
        uptime_minutes = max(1, uptime_seconds // 60)
        message = (
            "📡 Bot status\n\n"
            f"Version: {APP_VERSION}\n"
            f"Uptime: {uptime_minutes} min\n"
            f"Monitoring: {len(self.monitored_tokens)} tokens\n"
            f"Ready: {ready_count}\n"
            f"Alerts saved: {len(self.alerts)}\n"
            f"Last scan: {self.last_scan_at or 'not yet'}\n"
            f"Last scan found: {self.last_scan_found}\n"
            f"Last scan ready: {self.last_scan_ready}\n"
            f"Scan interval: {self.scan_interval_seconds}s\n"
            f"Min ATH MC: ${self.api_client.min_ath_market_cap:,.0f}\n"
            f"Min drop: {self.api_client.min_drop_from_ath:.0f}%\n"
            f"Min liquidity: ${self.api_client.min_liquidity:,.0f}\n"
            f"Min volume: ${self.api_client.min_volume_24h:,.0f}\n"
            f"Min buy ratio: {self.api_client.min_buy_sell_ratio:.2f}\n"
            f"Cooldown: {self.alert_cooldown_seconds}s\n"
            f"Paper trade size: {self._format_money(self.paper_trade_size)}\n"
            f"Paper start balance: {self._format_money(self.paper_balance)}\n"
            f"Dashboard URL: {self._current_dashboard_url() or 'not set'}\n"
            f"Codex API: {'on' if self.api_client.use_codex_api and self.api_client.codex_api_key else 'off'}"
        )
        await self._send_text(update, context, message)

    async def watchlist(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._send_token_collection(update, context, list(self.monitored_tokens.items()), "Watchlist")

    async def ready(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        ready_tokens = [
            (address, token)
            for address, token in self.monitored_tokens.items()
            if self.api_client.has_confirmed_ath_revival(token)
        ]
        await self._send_token_collection(update, context, ready_tokens, "Ready Tokens")

    async def why(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        token_id = self._token_address_from_args(context)
        if not token_id:
            await self._send_text(update, context, "Use: /why <address_or_symbol>")
            return

        address, token = self._find_token(token_id)
        if not token:
            await self._send_text(update, context, "Token not found in watchlist. Run /scan first.")
            return

        if not token.get('ath_available') and not token.get('ath_error'):
            token.update(await self.api_client.fetch_ath_data(token))
            self._save_state()

        message = self._build_why_message(address, token)
        await self._send_text(update, context, message, disable_web_page_preview=True)

    def _build_brief_report(self) -> str:
        self._update_paper_journal()
        ready_tokens = [
            token for token in self.monitored_tokens.values()
            if self.api_client.has_confirmed_ath_revival(token)
        ]
        strong = [token for token in self.monitored_tokens.values() if self._grade_token(token) in {'A+', 'A'}]
        paper = self._paper_summary()
        best, worst = self._paper_top_rows(limit=1)
        api_bad = [source for source, item in self.api_client.health.items() if item.get('ok') is False]
        mood = "quiet"
        if len(ready_tokens) >= 10 or self.last_scan_ready >= 5:
            mood = "hot"
        elif len(ready_tokens) >= 3 or strong:
            mood = "warming up"

        best_text = f"{best[0].get('symbol', '???')} {self._format_pnl(best[0].get('pnl_1h'))}" if best else "no completed winner yet"
        worst_text = f"{worst[0].get('symbol', '???')} {self._format_pnl(worst[0].get('pnl_1h'))}" if worst else "no completed loser yet"
        api_text = ", ".join(api_bad) if api_bad else "all tracked APIs look ok"

        return (
            "🎙 Revival Brief\n\n"
            f"Market mood: {mood}.\n"
            f"Watchlist has {len(self.monitored_tokens)} tokens, {len(ready_tokens)} are alert-ready, "
            f"and {len(strong)} are A/A+ grade.\n\n"
            f"Paper equity is {self._format_money(paper['balance'])} "
            f"({paper['live_pnl_usd']:+.2f} USD). "
            f"1h win rate is {paper['win_rate_1h']:.1f}% over {paper['closed_1h']} trades.\n"
            f"Best 1h: {best_text}. Worst 1h: {worst_text}.\n\n"
            f"Strategy note: {self._paper_recommendation()}\n"
            f"API health: {api_text}.\n\n"
            "Plan: focus on Ready or A/A+ tokens with confirmed ATH, strong liquidity, and buyers stronger than sellers."
        )

    async def brief(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._send_text(update, context, self._build_brief_report(), disable_web_page_preview=True)

    async def dashboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        text = (
            "📊 Revival Dashboard\n\n"
            "Open the live monitor from Telegram. For true Telegram Mini App mode, set DASHBOARD_URL to a public HTTPS URL."
        )
        await self._send_text(
            update,
            context,
            text,
            reply_markup=InlineKeyboardMarkup([[self._dashboard_button()]])
        )

    async def errors(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        log_path = LOG_DIR / "revival_detector.log"
        if not log_path.exists():
            await self._send_text(update, context, "No log file yet.")
            return

        lines = log_path.read_text(errors="ignore").splitlines()
        error_lines = [
            line for line in lines
            if " ERROR " in line or " WARNING " in line or "Conflict:" in line
        ][-20:]
        if not error_lines:
            await self._send_text(update, context, "No recent warnings or errors.")
            return

        text = "⚠️ Recent errors\n\n" + "\n".join(error_lines)
        await self._send_text(update, context, text[-3900:])

    async def test_alert(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = self._get_user(update)
        if user:
            self._ensure_user_settings(user.id)
            self._save_state()

        test_ohlcv = [
            {'open': 0.000052, 'high': 0.000060, 'low': 0.000041, 'close': 0.000044, 'volume': 18000},
            {'open': 0.000044, 'high': 0.000047, 'low': 0.000028, 'close': 0.000031, 'volume': 22000},
            {'open': 0.000031, 'high': 0.000034, 'low': 0.000017, 'close': 0.000018, 'volume': 26000},
            {'open': 0.000018, 'high': 0.000020, 'low': 0.000010, 'close': 0.000011, 'volume': 14000},
            {'open': 0.000011, 'high': 0.000015, 'low': 0.000010, 'close': 0.000013, 'volume': 30000},
            {'open': 0.000013, 'high': 0.000021, 'low': 0.000012, 'close': 0.000017, 'volume': 47000},
            {'open': 0.000017, 'high': 0.000029, 'low': 0.000015, 'close': 0.000026, 'volume': 68000},
            {'open': 0.000026, 'high': 0.000034, 'low': 0.000023, 'close': 0.000031, 'volume': 81000},
            {'open': 0.000031, 'high': 0.000038, 'low': 0.000027, 'close': 0.000029, 'volume': 62000},
            {'open': 0.000029, 'high': 0.000041, 'low': 0.000028, 'close': 0.000039, 'volume': 94000},
        ]
        sample = {
            'address': 'test-candlestick-chart',
            'name': 'Test Revival',
            'symbol': 'TEST',
            'price': 0.000039,
            'volume_24h': 125000,
            'liquidity': 18000,
            'buys_24h': 520,
            'sells_24h': 310,
            'ath_available': True,
            'ath_market_cap': 250000,
            'drop_from_ath': 76.4,
            'revival_score': 88,
            'signal_reasons': ['test alert', 'candlestick chart', 'buyers stronger than sellers'],
            'chart_ohlcv': test_ohlcv,
            'chart_image_url': None,
            'url': 'https://dexscreener.com/solana/So11111111111111111111111111111111111111112'
        }

        await self._send_candidate_alert(self.app, sample.get('address', 'test'), sample, force=True)
        await self._send_text(update, context, "Test alert sent.")

    async def set_min_ath(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_min_ath 150000")
            return
        try:
            self.api_client.min_ath_market_cap = float(context.args[0])
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("MIN_ATH_MARKET_CAP", str(int(self.api_client.min_ath_market_cap)))
        await self._send_text(update, context, f"Min ATH MC set to ${self.api_client.min_ath_market_cap:,.0f}")

    async def set_liquidity(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_liquidity 5000")
            return
        try:
            self.api_client.min_liquidity = float(context.args[0])
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("MIN_LIQUIDITY", str(int(self.api_client.min_liquidity)))
        await self._send_text(update, context, f"Min liquidity set to ${self.api_client.min_liquidity:,.0f}")

    async def set_min_drop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_min_drop 80")
            return
        try:
            self.api_client.min_drop_from_ath = float(context.args[0])
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("MIN_DROP_FROM_ATH", str(int(self.api_client.min_drop_from_ath)))
        await self._send_text(update, context, f"Min drop set to {self.api_client.min_drop_from_ath:.0f}%")

    async def set_min_volume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_min_volume 50000")
            return
        try:
            self.api_client.min_volume_24h = float(context.args[0])
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("MIN_VOLUME_24H", str(int(self.api_client.min_volume_24h)))
        await self._send_text(update, context, f"Min 24h volume set to ${self.api_client.min_volume_24h:,.0f}")

    async def set_buy_ratio(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_buy_ratio 1.3")
            return
        try:
            self.api_client.min_buy_sell_ratio = float(context.args[0])
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("MIN_BUY_SELL_RATIO", str(self.api_client.min_buy_sell_ratio))
        await self._send_text(update, context, f"Min buy/sell ratio set to {self.api_client.min_buy_sell_ratio:.2f}")

    async def set_cooldown(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_cooldown 3600")
            return
        try:
            self.alert_cooldown_seconds = max(60, int(context.args[0]))
        except ValueError:
            await self._send_text(update, context, "Value must be seconds.")
            return
        self._update_env_value("ALERT_COOLDOWN", str(self.alert_cooldown_seconds))
        await self._send_text(update, context, f"Alert cooldown set to {self.alert_cooldown_seconds}s")

    async def set_paper_size(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_paper_size 1000")
            return
        try:
            self.paper_trade_size = max(1, float(context.args[0]))
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("PAPER_TRADE_SIZE", str(int(self.paper_trade_size) if self.paper_trade_size.is_integer() else self.paper_trade_size))
        await self._send_text(update, context, f"Paper trade size set to {self._format_money(self.paper_trade_size)}")

    async def set_paper_balance(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_paper_balance 10000")
            return
        try:
            self.paper_balance = max(1, float(context.args[0]))
        except ValueError:
            await self._send_text(update, context, "Value must be a number.")
            return
        self._update_env_value("PAPER_BALANCE", str(int(self.paper_balance) if self.paper_balance.is_integer() else self.paper_balance))
        await self._send_text(update, context, f"Paper start balance set to {self._format_money(self.paper_balance)}")

    async def set_scan_interval(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await self._send_text(update, context, "Use: /set_scan_interval 300")
            return
        try:
            self.scan_interval_seconds = max(60, int(context.args[0]))
        except ValueError:
            await self._send_text(update, context, "Value must be seconds.")
            return
        self._update_env_value("SCAN_INTERVAL", str(self.scan_interval_seconds))
        await self._send_text(update, context, f"Scan interval set to {self.scan_interval_seconds}s")

    async def daily_report(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        card_path = self._render_daily_paper_card()
        chat_id = update.effective_chat.id if update.effective_chat else None
        if chat_id and card_path:
            with card_path.open("rb") as handle:
                await context.bot.send_photo(chat_id=chat_id, photo=handle, caption=self._build_daily_report())
            return
        await self._send_text(update, context, self._build_daily_report())

    async def export(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        fmt = context.args[0].lower() if context.args else "csv"
        if fmt not in {"csv", "json"}:
            await self._send_text(update, context, "Use: /export or /export json")
            return
        path = export_watchlist(self.monitored_tokens, EXPORT_DIR, fmt)
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not chat_id:
            await self._send_text(update, context, f"Export saved: {path}")
            return
        with path.open("rb") as handle:
            await context.bot.send_document(chat_id=chat_id, document=handle, filename=path.name)

    def _build_daily_report(self) -> str:
        ready_tokens = [
            token for token in self.monitored_tokens.values()
            if self.api_client.has_confirmed_ath_revival(token)
        ]
        grade_counts = {}
        for token in self.monitored_tokens.values():
            grade = self._grade_token(token)
            grade_counts[grade] = grade_counts.get(grade, 0) + 1

        top = sorted(
            ready_tokens,
            key=lambda item: (
                self.api_client._to_float(item.get('revival_score'), 0),
                self.api_client._to_float(item.get('volume_24h'), 0)
            ),
            reverse=True
        )[:5]
        top_text = ""
        for token in top:
            top_text += (
                f"\n• {token.get('symbol', '???')} {self._grade_token(token)} "
                f"score {token.get('revival_score', 0):.0f}, "
                f"drop {self._format_percent(token.get('drop_from_ath'))}, "
                f"vol {self._format_money(token.get('volume_24h'))}"
            )
        if not top_text:
            top_text = "\nNo alert-ready tokens yet."

        self._update_paper_journal()
        paper = self._paper_summary()
        best, worst = self._paper_top_rows(limit=1)
        best_text = (
            f"{best[0].get('symbol', '???')} {self._format_pnl(best[0].get('pnl_1h'))}"
            if best else "limited"
        )
        worst_text = (
            f"{worst[0].get('symbol', '???')} {self._format_pnl(worst[0].get('pnl_1h'))}"
            if worst else "limited"
        )

        return (
            "📊 Daily Revival Report\n\n"
            f"Monitoring: {len(self.monitored_tokens)}\n"
            f"Alert-ready: {len(ready_tokens)}\n"
            f"Alerts stored: {len(self.alerts)}\n"
            f"Last scan found: {self.last_scan_found}\n"
            f"Last scan ready: {self.last_scan_ready}\n"
            f"Grades: A+={grade_counts.get('A+', 0)}, A={grade_counts.get('A', 0)}, "
            f"B={grade_counts.get('B', 0)}, C={grade_counts.get('C', 0)}\n"
            f"\nPaper equity: {self._format_money(paper['balance'])} ({paper['live_pnl_usd']:+.2f} USD)\n"
            f"Paper 1h win rate: {paper['win_rate_1h']:.1f}% / {paper['closed_1h']} trades\n"
            f"Best/Worst 1h: {best_text} / {worst_text}\n"
            f"Paper recommendation: {self._paper_recommendation()}\n"
            f"\nTop ready:{top_text}\n\n"
            f"{self._build_brief_report()}"
        )

    async def clear_state(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        self.monitored_tokens = {}
        self.alerts = []
        self.paper_journal = []
        self.alert_cooldowns = {}
        self.last_scan_at = None
        self.last_scan_found = 0
        self.last_scan_ready = 0
        self._save_state()
        await self._send_text(update, context, "Cleared watchlist, alerts, and paper journal.")

    async def _send_token_collection(self, update: Update, context: ContextTypes.DEFAULT_TYPE, tokens, title: str):
        if not tokens:
            await self._send_text(update, context, f"{title} is empty. Run /scan first.")
            return

        try:
            page = max(1, int(context.args[0])) if context.args else 1
        except ValueError:
            page = 1

        per_page = 10
        total = len(tokens)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        page_tokens = tokens[start:start + per_page]
        await self._enrich_visible_tokens(page_tokens)
        self._save_state()

        text = f"📋 {title} ({page}/{total_pages})\n\n"
        for address, token in page_tokens:
            text += (
                f"• {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n"
                f"  Status: {self._token_status(token)}\n"
                f"  ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
                f"  Drop: {self._format_percent(token.get('drop_from_ath'))}\n"
                f"  Volume: {self._format_money(token.get('volume_24h'))}\n"
                f"  Why: /why {address}\n\n"
            )

        await self._send_text(update, context, text, disable_web_page_preview=True)

    async def settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show current settings and setup options"""
        user_id = self._get_user(update).id
        settings = self._ensure_user_settings(user_id)
        self.users_configuring_settings.add(user_id)

        settings_message = (
            "⚙️ *Detection Settings* ⚙️\n\n"
            "📊 *Current Configuration:*\n"
            f"1. Minimum peak: ${settings['min_peak']/1000}K\n"
            f"2. Minimum drop: {settings['min_drop']}%\n"
            f"3. Minimum holders: {settings['min_holders']}\n"
            f"4. Maximum whale: {settings['max_whale']}%\n"
            f"5. DEX paid only: {'✅ Yes' if settings['dex_paid_only'] else '❌ No'}\n"
            f"6. Notifications: {'✅ Enabled' if settings['notification_enabled'] else '❌ Disabled'}\n\n"
            "🔧 *Adjust Settings:*\n"
            "Reply with the number you want to change, or 'done' to finish.\n"
            "Example: '1 50000' to change min peak to $50K"
        )

        await self._send_text(
            update,
            context,
            settings_message,
            parse_mode="Markdown"
        )

        return

    async def setup_filters(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle filter setup"""
        user_id = self._get_user(update).id
        if user_id not in self.users_configuring_settings:
            return

        settings = self._ensure_user_settings(user_id)
        text = update.effective_message.text.strip().lower()

        if text == 'done':
            self.users_configuring_settings.discard(user_id)
            self._save_state()
            await self._send_text(update, context, "✅ Settings saved!")
            return

        try:
            parts = text.split()
            if len(parts) != 2:
                raise ValueError("Invalid format")

            setting_num = int(parts[0])
            setting_value = parts[1]

            # Validate and update setting
            if setting_num == 1:  # Min peak
                value = float(setting_value) * 1000  # Convert K to $
                settings['min_peak'] = int(value)
                await self._send_text(update, context, f"✅ Min peak set to ${value/1000}K")

            elif setting_num == 2:  # Min drop
                value = int(setting_value)
                if 10 <= value <= 90:
                    settings['min_drop'] = value
                    await self._send_text(update, context, f"✅ Min drop set to {value}%")
                else:
                    await self._send_text(update, context, "❌ Drop must be between 10% and 90%")

            elif setting_num == 3:  # Min holders
                value = int(setting_value)
                settings['min_holders'] = value
                await self._send_text(update, context, f"✅ Min holders set to {value}")

            elif setting_num == 4:  # Max whale
                value = int(setting_value)
                if 5 <= value <= 50:
                    settings['max_whale'] = value
                    await self._send_text(update, context, f"✅ Max whale set to {value}%")
                else:
                    await self._send_text(update, context, "❌ Whale limit must be between 5% and 50%")

            elif setting_num == 5:  # DEX paid only
                value = setting_value.lower() in ['yes', 'true', '1', 'on']
                settings['dex_paid_only'] = value
                status = "✅ Enabled" if value else "❌ Disabled"
                await self._send_text(update, context, f"{status} DEX paid only filter")

            elif setting_num == 6:  # Notifications
                value = setting_value.lower() in ['yes', 'true', '1', 'on']
                settings['notification_enabled'] = value
                status = "✅ Enabled" if value else "❌ Disabled"
                await self._send_text(update, context, f"{status} notifications")

            else:
                await self._send_text(update, context, "❌ Invalid setting number (1-6)")

        except (ValueError, IndexError) as e:
            await self._send_text(
                update,
                context,
                "❌ Invalid format. Use: '[number] [value]'\n"
                "Example: '1 50000' or '5 yes'"
            )

        self._save_state()
        # Show current settings again
        await self.show_current_settings(update, context)

    async def show_current_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show current settings in a compact format"""
        user_id = self._get_user(update).id
        settings = self._ensure_user_settings(user_id)

        message = (
            "📋 *Current Settings:*\n"
            f"1. Peak: ${settings['min_peak']/1000}K\n"
            f"2. Drop: {settings['min_drop']}%\n"
            f"3. Holders: {settings['min_holders']}\n"
            f"4. Whale: {settings['max_whale']}%\n"
            f"5. DEX paid: {'✅' if settings['dex_paid_only'] else '❌'}\n"
            f"6. Notifications: {'✅' if settings['notification_enabled'] else '❌'}\n\n"
            "Reply with changes or 'done' to finish."
        )

        await self._send_text(update, context, message, parse_mode="Markdown")

    async def show_monitored(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show currently monitored tokens"""
        if not self.monitored_tokens:
            await self._send_text(update, context, "🔍 No tokens being monitored yet. Try /scan to find some!")
            return

        page = 1
        if context.args:
            try:
                page = max(1, int(context.args[0]))
            except ValueError:
                page = 1

        await self._send_monitor_page(update, context, page)

    async def _send_monitor_page(self, update: Update, context: ContextTypes.DEFAULT_TYPE, page: int):
        per_page = 10
        tokens = list(self.monitored_tokens.items())
        total = len(tokens)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(max(1, page), total_pages)
        start = (page - 1) * per_page
        end = start + per_page
        page_tokens = tokens[start:end]

        await self._enrich_visible_tokens(page_tokens)

        message_text = f"📊 *Monitored Tokens* ({page}/{total_pages})\n\n"
        for address, token in page_tokens:
            reasons = ', '.join(token.get('signal_reasons', [])[:3]) or 'active token'
            message_text += (
                f"🔹 {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n"
                f"   🔥 Score: {token.get('revival_score', 0):.0f}/100\n"
                f"   ✅ DEX paid: {'yes' if token.get('dex_paid') else 'no'}\n"
                f"   🎯 Reasons: {reasons}\n"
                f"   🏔 ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
                f"   📉 Drop from ATH: {self._format_percent(token.get('drop_from_ath'))}\n"
                f"   👥 Holders: {self._format_count(token.get('holders'))}\n"
                f"   🐋 Largest whale: {self._format_percent(token.get('whale_percent'))}\n"
                f"   💰 Price: ${token.get('price', 0):,.8f}\n"
                f"   📈 Volume 24h: ${token.get('volume_24h', 0):,.0f}\n"
                f"   💧 Liquidity: ${token.get('liquidity', 0):,.0f}\n"
                f"   🟢 Buys/Sells: {token.get('buys_24h', 0):.0f}/{token.get('sells_24h', 0):.0f}\n"
                f"   🔗 {token.get('url', '')}\n\n"
            )

        message_text += f"🔢 Showing {start + 1}-{min(end, total)} of {total} tokens"

        buttons = []
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"monitor_page:{page - 1}"))
        if page < total_pages:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"monitor_page:{page + 1}"))
        if nav:
            buttons.append(nav)

        await self._send_text(
            update,
            context,
            message_text,
            parse_mode="Markdown",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None
        )

    async def _enrich_visible_tokens(self, page_tokens):
        for address, token in page_tokens:
            try:
                if not token.get('ath_available') and not token.get('ath_error'):
                    token.update(await self.api_client.fetch_ath_data(token))
                if (
                    self.api_client.holder_lookup_limit > 0
                    and not token.get('holder_data_available')
                    and not token.get('holder_error')
                ):
                    token.update(await self.api_client.fetch_holder_risk(address))
            except Exception as exc:
                logger.warning(f"Failed to enrich visible token {address}: {exc}")

    def _format_money(self, value):
        try:
            value = float(value or 0)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            return "limited"
        return f"${value:,.0f}"

    def _format_percent(self, value):
        try:
            value = float(value or 0)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            return "limited"
        return f"{value:.1f}%"

    def _format_count(self, value):
        if value is None:
            return "limited"
        try:
            value = float(value)
        except (TypeError, ValueError):
            return "limited"
        return f"{value:,.0f}"

    async def show_alerts(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show recent alerts (placeholder)"""
        if not self.alerts:
            await self._send_text(
                update,
                context,
                "🔔 *Recent Alerts*\n\n"
                "No alerts yet. When a revival is detected, you'll see it here! 🚀\n\n"
                "💡 *What to expect:*\n"
                "• Token name and symbol\n"
                "• Current price and volume\n"
                "• Buy/sell ratio\n"
                "• Chart link\n"
                "• Quick buy button",
                parse_mode="Markdown"
            )
            return

        message_text = "🔔 *Recent Alerts*\n\n"
        for alert in self.alerts[:10]:
            message_text += (
                f"🚨 {alert.get('name', 'Unknown')} ({alert.get('symbol', '???')})\n"
                f"   Score: {alert.get('revival_score', 0)}/100\n"
                f"   Volume: ${alert.get('volume_24h', 0):,.2f}\n"
                f"   Detected: {alert.get('alert_time', 'unknown')}\n\n"
            )

        await self._send_text(
            update,
            context,
            message_text,
            parse_mode="Markdown"
        )

    async def show_paper_journal(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show virtual trades created from alerts."""
        try:
            page = int(context.args[0]) if context.args else 1
        except (ValueError, IndexError):
            page = 1
        await self._send_paper_page(update, context, page)

    async def button_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle button callbacks"""
        query = update.callback_query
        await query.answer()

        data = query.data

        if data == "settings":
            await self.settings(update, context)
        elif data == "monitored":
            await self.show_monitored(update, context)
        elif data == "ready":
            await self.ready(update, context)
        elif data == "status":
            await self.status(update, context)
        elif data.startswith("why_token:"):
            address = data.split(":", 1)[1]
            token = self.monitored_tokens.get(address)
            if not token:
                await self._send_text(update, context, "Token not found in watchlist.")
                return
            await self._send_text(
                update,
                context,
                self._build_why_message(address, token),
                disable_web_page_preview=True
            )
        elif data.startswith("mute_token:"):
            address = data.split(":", 1)[1]
            token = self.monitored_tokens.pop(address, None)
            self._save_state()
            await self._send_text(update, context, f"Muted {token.get('symbol', address) if token else address}.")
        elif data.startswith("monitor_page:"):
            try:
                page = int(data.split(":", 1)[1])
            except (IndexError, ValueError):
                page = 1
            await self._send_monitor_page(update, context, page)
        elif data == "alerts":
            await self.show_alerts(update, context)
        elif data == "paper":
            await self.show_paper_journal(update, context)
        elif data.startswith("paper_page:"):
            try:
                page = int(data.split(":", 1)[1])
            except (IndexError, ValueError):
                page = 1
            await self._send_paper_page(update, context, page)
        elif data.startswith("paper_token:"):
            address = data.split(":", 1)[1]
            await self._send_paper_token_detail(update, context, address)
        elif data == "top_paper":
            await self.top_paper(update, context)
        elif data == "brief":
            await self.brief(update, context)
        elif data == "help":
            await self.help_command(update, context)

    async def cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Cancel current operation"""
        user = self._get_user(update)
        if user:
            self.users_configuring_settings.discard(user.id)
        await self._send_text(update, context, "🔄 Operation cancelled.")
        return

    async def _monitor_tokens_periodically(self, app: Application):
        """Background task to monitor tokens for revival patterns"""
        while True:
            try:
                await self._process_dashboard_actions(app)
                logger.info("Starting token scan for revival candidates...")
                candidates = await self.api_client.scan_for_revival_candidates()

                # Add new candidates to monitoring
                for token in candidates:
                    if len(self.monitored_tokens) >= self.max_monitored_tokens:
                        break
                    address = token.get('address')
                    if not address:
                        logger.warning("Skipping candidate without address")
                        continue
                    if address not in self.monitored_tokens:
                        self.monitored_tokens[address] = token
                        logger.info(f"Added token to monitoring: {token.get('name', address)}")
                        await self._send_candidate_alert(app, address, token)
                        self._save_state()

                # Check each monitored token for revival patterns
                for index, (address, token) in enumerate(list(self.monitored_tokens.items())):
                    if index < self.refresh_existing_limit:
                        refreshed = await self.api_client.fetch_token_details(address)
                        if refreshed:
                            token.update(refreshed)
                            token.update(await self.api_client.fetch_dex_paid_status(address))
                            score, reasons, gaps = self.api_client._score_revival_candidate(token)
                            token.update({
                                'revival_score': score,
                                'signal_reasons': reasons,
                                'data_gaps': gaps,
                            })
                            if self.api_client._meets_basic_revival_criteria(token):
                                token.pop('ath_error', None)
                                token.update(await self.api_client.fetch_ath_data(token))
                            token['alert_ready'] = self.api_client.has_confirmed_ath_revival(token)
                            token['signal_grade'] = self.api_client.signal_grade(token)

                        activity = await self.api_client.monitor_token_activity(address)
                        historical = await self.api_client.fetch_historical_prices(address)

                        if activity and historical:
                            score = await self.api_client.detect_revival_pattern(activity, historical)
                            if score >= 70:  # High confidence revival
                                alert = {
                                    **token,
                                    **activity,
                                    'revival_score': score,
                                    'alert_time': datetime.utcnow().isoformat()
                                }
                                await self._send_candidate_alert(app, address, alert)

                self.last_scan_at = datetime.utcnow().isoformat()
                self.last_scan_found = len(candidates)
                self.last_scan_ready = sum(1 for token in candidates if token.get('alert_ready'))
                self._update_paper_journal()
                await self._send_paper_reports_if_due(app)
                await self._send_api_health_alerts_if_due(app)
                await self._send_daily_report_if_due(app)
                self._save_state()
                logger.info(f"Monitoring {len(self.monitored_tokens)} tokens. Found {len(candidates)} new candidates.")
                await asyncio.sleep(self.scan_interval_seconds)

            except Exception as e:
                logger.error(f"Error in monitoring loop: {str(e)}")
                await asyncio.sleep(60)  # Wait before retrying

    async def _send_daily_report_if_due(self, app: Application):
        now = datetime.now()
        today = now.date().isoformat()
        if now.hour != self.daily_report_hour or self.last_daily_report_date == today:
            return
        report = self._build_daily_report()
        card_path = self._render_daily_paper_card()
        for user_id, settings in self.user_settings.items():
            if not settings.get('notification_enabled', True):
                continue
            try:
                if card_path:
                    with card_path.open("rb") as handle:
                        await app.bot.send_photo(chat_id=user_id, photo=handle, caption=report)
                else:
                    await app.bot.send_message(chat_id=user_id, text=report)
            except Exception as exc:
                logger.error(f"Daily report failed for user {user_id}: {exc}")
        self.last_daily_report_date = today

    async def _send_candidate_alert(self, app: Application, address: str, token: Dict, force: bool = False):
        if not token.get('ath_available') and not token.get('ath_error'):
            try:
                token.update(await self.api_client.fetch_ath_data(token))
            except Exception as exc:
                logger.error(f"ATH refresh failed for {address}: {exc}")

        if not force and not self.api_client.has_confirmed_ath_revival(token):
            logger.info(
                "Skipping alert for %s: ATH filter not confirmed (ath_mc=%s, drop=%s, available=%s)",
                address,
                token.get('ath_market_cap'),
                token.get('drop_from_ath'),
                token.get('ath_available')
            )
            return

        last_alert_at = self.alert_cooldowns.get(address, 0)
        if not force and time.time() - last_alert_at < self.alert_cooldown_seconds:
            if not self._alert_signal_improved(address, token):
                logger.info("Skipping repeated alert for %s: signal did not improve enough", address)
                return

        self.alert_cooldowns[address] = time.time()
        self.alert_snapshots[address] = {
            'revival_score': token.get('revival_score'),
            'volume_24h': token.get('volume_24h'),
            'price_change_h1': token.get('price_change_h1'),
            'buys_24h': token.get('buys_24h'),
            'sells_24h': token.get('sells_24h'),
        }
        alert_time = datetime.utcnow().isoformat()
        alert = {
            **token,
            'alert_time': alert_time
        }
        self.alerts.insert(0, alert)
        if len(self.alerts) > 50:
            self.alerts = self.alerts[:50]
        self._record_paper_trade(address, token, alert_time)
        self._save_state()

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📈 Chart", url=token.get('url') or f"https://dexscreener.com/solana/{address}"),
                InlineKeyboardButton("💰 Buy", url=f"https://pump.fun/{address}")
            ],
            [
                InlineKeyboardButton("🔎 Why?", callback_data=f"why_token:{address}"),
                InlineKeyboardButton("📒 Paper", callback_data=f"paper_token:{address}")
            ],
            [
                InlineKeyboardButton("🔇 Mute", callback_data=f"mute_token:{address}")
            ]
        ])
        reasons = ', '.join(token.get('signal_reasons', [])[:4]) or 'revival signal'
        grade = self._grade_token(token)
        risk_score, risk_reasons = self._token_risk(token)
        risk_label = "high" if risk_score >= 60 else "medium" if risk_score >= 30 else "low"
        risk_text = ', '.join(risk_reasons) or 'no major risk flags'
        caption = (
            "🚨 REVIVAL ALERT 🚨\n\n"
            f"🔹 {token.get('name', 'Unknown')} ({token.get('symbol', '???')})\n"
            f"🏆 Grade: {grade}\n"
            f"🔥 Score: {token.get('revival_score', 0):.0f}/100\n"
            f"🛡 Risk: {risk_score}/100 {risk_label} ({risk_text})\n"
            f"🎯 {reasons}\n\n"
            f"💰 Price: ${token.get('price', 0):,.8f}\n"
            f"📈 Volume 24h: ${token.get('volume_24h', 0):,.0f}\n"
            f"💧 Liquidity: ${token.get('liquidity', 0):,.0f}\n"
            f"🟢 Buys/Sells: {token.get('buys_24h', 0):.0f}/{token.get('sells_24h', 0):.0f}\n"
            f"🏔 ATH MC: {self._format_money(token.get('ath_market_cap'))}\n"
            f"📉 Drop from ATH: {self._format_percent(token.get('drop_from_ath'))}"
        )
        photo_url = token.get('chart_image_url')

        for user_id, settings in self.user_settings.items():
            if not settings.get('notification_enabled', True):
                continue
            try:
                chart_path = self._render_local_candlestick_chart(address, token)
                if photo_url or chart_path:
                    if not chart_path:
                        chart_path = await self._download_chart_image(address, photo_url)
                    if not chart_path:
                        token.pop('chart_image_url', None)
                        cache_key = token.get('pair_address') or token.get('address')
                        if cache_key:
                            self.api_client.ath_cache.pop(cache_key, None)
                        try:
                            token.update(await self.api_client.fetch_ath_data(token))
                            self._save_state()
                            photo_url = token.get('chart_image_url')
                            chart_path = self._render_local_candlestick_chart(address, token)
                            if not chart_path:
                                chart_path = await self._download_chart_image(address, photo_url)
                        except Exception as chart_refresh_error:
                            logger.error(f"Chart refresh failed for {address}: {chart_refresh_error}")

                    if chart_path:
                        with chart_path.open("rb") as chart_file:
                            await app.bot.send_photo(
                                chat_id=user_id,
                                photo=chart_file,
                                caption=caption,
                                reply_markup=keyboard
                            )
                    else:
                        await app.bot.send_photo(
                            chat_id=user_id,
                            photo=photo_url,
                            caption=caption,
                            reply_markup=keyboard
                        )
                else:
                    await app.bot.send_message(
                        chat_id=user_id,
                        text=caption,
                        reply_markup=keyboard,
                        disable_web_page_preview=False
                    )
            except Exception as e:
                logger.error(f"Failed to send alert to user {user_id}: {str(e)}")
                try:
                    await app.bot.send_message(
                        chat_id=user_id,
                        text=caption,
                        reply_markup=keyboard,
                        disable_web_page_preview=False
                    )
                except Exception as fallback_error:
                    logger.error(f"Fallback alert failed for user {user_id}: {str(fallback_error)}")

    async def _send_alert_message(self, update: Update, alert: Dict):
        """Send a formatted alert message with buttons"""
        token_name = alert.get('name', 'Unknown')
        token_symbol = alert.get('symbol', '???')
        token_address = alert.get('address', '')

        # Create chart and buy buttons
        keyboard = [
            [InlineKeyboardButton("📈 View Chart", url=f"https://dexscreener.com/solana/{token_address}")],
            [InlineKeyboardButton("💰 Buy Now", url=f"https://pump.fun/{token_address}")],
            [InlineKeyboardButton("🔍 More Info", url=f"https://solscan.io/token/{token_address}")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        message = (
            f"🚨 *REVIVAL ALERT!* 🚨\n\n"
            f"� {token_name} ({token_symbol})\n"
            f"💰 *Price:* ${alert.get('price', 0):,.6f}\n"
            f"📈 *Volume (24h):* ${alert.get('volume_24h', 0):,.2f}\n"
            f"👥 *Holders:* {alert.get('holders', 0)}\n"
            f"💧 *Liquidity:* ${alert.get('liquidity', 0):,.2f}\n"
            f"🔥 *Revival Score:* {alert.get('revival_score', 0)}/100\n"
            f"📉 *From ATH:* {alert.get('ath_drop_percent', 0)}%\n"
            f"� *Detected:* {alert.get('alert_time', 'just now')}\n\n"
            "⚠️ *This is not financial advice. Always DYOR!*"
        )

        await self._send_text(
            update,
            context,
            message,
            parse_mode="Markdown",
            reply_markup=reply_markup
        )

    async def error_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle errors gracefully"""
        if isinstance(context.error, Conflict):
            logger.warning("Another bot instance is already polling Telegram updates. Stop the duplicate process.")
            return

        logger.error(f"Error occurred: {context.error}", exc_info=context.error)

    def run(self):
        """Start the bot"""
        logger.info("Starting Revival Detector Bot...")
        logger.info(f"Code version: {APP_VERSION}")
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)

def acquire_single_instance_lock() -> bool:
    global LOCK_HANDLE
    LOCK_HANDLE = LOCK_FILE.open("w")
    try:
        fcntl.flock(LOCK_HANDLE, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        owner = LOCK_FILE.read_text(errors="ignore").strip() if LOCK_FILE.exists() else "unknown"
        logger.error("Another Revival Detector instance is already running (pid %s). Stop it before starting a new one.", owner or "unknown")
        return False
    LOCK_HANDLE.seek(0)
    LOCK_HANDLE.truncate()
    LOCK_HANDLE.write(str(os.getpid()))
    LOCK_HANDLE.flush()
    return True

if __name__ == "__main__":
    # Check if bot token is set
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN not set in environment variables")
        exit(1)
    if not acquire_single_instance_lock():
        exit(1)

    # Create and run bot
    bot = RevivalDetectorBot()
    bot.run()
