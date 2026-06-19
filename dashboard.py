#!/usr/bin/env python3
"""Local live web dashboard for Revival Detector."""

import argparse
import asyncio
import csv
import io
import json
import mimetypes
import os
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import ClientSession, web


PROJECT_DIR = Path(__file__).resolve().parent
DATA_DIR = PROJECT_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
CHART_DIR = DATA_DIR / "charts"

DEFAULT_DASHBOARD_SETTINGS = {
    "min_ath": 100000,
    "min_drop": 70,
    "min_liquidity": 5000,
    "min_volume": 50000,
    "min_buy_ratio": 1.0,
    "paper_size": 100,
}

DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN", "")


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        state = json.loads(STATE_FILE.read_text())
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def save_state(state):
    tmp_path = STATE_FILE.with_suffix(".dashboard.tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True, default=str))
    tmp_path.replace(STATE_FILE)


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0


def _check_dashboard_token(request):
    if not DASHBOARD_TOKEN:
        return
    supplied = request.headers.get("X-Dashboard-Token") or request.query.get("token")
    if supplied != DASHBOARD_TOKEN:
        raise web.HTTPUnauthorized(text="Dashboard token required")


def token_ready(token):
    return bool(
        token.get("ath_available") is True
        and _num(token.get("ath_market_cap")) >= 100_000
        and _num(token.get("drop_from_ath")) >= 70
    )


def token_grade(token):
    return token.get("signal_grade") or "C"


def token_hot_score(token):
    score = _num(token.get("revival_score"))
    volume_1h = _num(token.get("volume_1h"))
    volume_24h = _num(token.get("volume_24h"))
    liquidity = _num(token.get("liquidity"))
    buys = _num(token.get("buys_24h"))
    sells = _num(token.get("sells_24h"))
    price_h1 = _num(token.get("price_change_h1"))
    buy_ratio = buys / max(sells, 1)

    hot = score
    hot += min(volume_1h / 2_000, 25)
    hot += min(volume_24h / 100_000, 20)
    hot += min(liquidity / 5_000, 15)
    hot += min(max(buy_ratio - 1, 0) * 12, 18)
    hot += min(max(price_h1, 0) / 4, 15)
    return round(hot, 1)


def token_quality(token):
    liquidity = _num(token.get("liquidity"))
    volume_24h = _num(token.get("volume_24h"))
    buys = _num(token.get("buys_24h"))
    sells = _num(token.get("sells_24h"))
    ath = _num(token.get("ath_market_cap"))
    drop = _num(token.get("drop_from_ath"))

    if ath >= 100_000 and drop >= 70 and liquidity >= 5_000 and volume_24h >= 50_000 and buys >= sells:
        return "Send alert"
    if liquidity >= 3_000 and volume_24h >= 15_000 and buys >= sells * 0.9:
        return "Hot"
    if volume_24h >= 5_000 or liquidity >= 2_000:
        return "Watch"
    return "High risk"


def token_why(token):
    parts = []
    ath = _num(token.get("ath_market_cap"))
    drop = _num(token.get("drop_from_ath"))
    volume_1h = _num(token.get("volume_1h"))
    volume_24h = _num(token.get("volume_24h"))
    liquidity = _num(token.get("liquidity"))
    buys = _num(token.get("buys_24h"))
    sells = _num(token.get("sells_24h"))
    price_h1 = _num(token.get("price_change_h1"))

    if ath:
        parts.append(f"ATH ${ath/1000:.0f}K" if ath < 1_000_000 else f"ATH ${ath/1_000_000:.1f}M")
    if drop:
        parts.append(f"drop {drop:.0f}%")
    if volume_1h:
        parts.append(f"1h vol ${volume_1h/1000:.0f}K")
    elif volume_24h:
        parts.append(f"24h vol ${volume_24h/1000:.0f}K")
    if buys or sells:
        side = "buyers>" if buys > sells else "sellers>"
        parts.append(f"{side} {int(buys)}/{int(sells)}")
    if liquidity:
        parts.append(f"liq ${liquidity/1000:.0f}K")
    if price_h1 > 0:
        parts.append(f"1h +{price_h1:.0f}%")
    return ", ".join(parts[:4]) or "waiting for stronger signal"


def token_risk(token):
    risk = 0
    reasons = []
    liquidity = _num(token.get("liquidity"))
    volume_24h = _num(token.get("volume_24h"))
    buys = _num(token.get("buys_24h"))
    sells = _num(token.get("sells_24h"))
    price_h1 = _num(token.get("price_change_h1"))
    drop = _num(token.get("drop_from_ath"))
    whale = _num(token.get("largest_whale_percent"))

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


def token_backtest(token):
    candles = _compact_candles(token.get("chart_ohlcv"), limit=120)
    closes = [c["close"] for c in candles if c.get("close")]
    if len(closes) < 2:
        return {"available": False}
    entry = closes[0]
    now = closes[-1]
    max_close = max(closes)
    min_close = min(closes)
    return {
        "available": True,
        "entry": entry,
        "now": now,
        "pnl": ((now / entry) - 1) * 100 if entry else 0,
        "max_profit": ((max_close / entry) - 1) * 100 if entry else 0,
        "max_drawdown": ((min_close / entry) - 1) * 100 if entry else 0,
    }


def _parse_iso_time(value):
    if not value:
        return None
    try:
        normalized = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _candle_price_at_or_after(candles, target_ts):
    if not target_ts:
        return None
    sorted_candles = sorted(
        [c for c in candles if c.get("time") and c.get("close")],
        key=lambda c: c["time"],
    )
    for candle in sorted_candles:
        if _num(candle.get("time")) >= target_ts:
            return _num(candle.get("close"))
    return _num(sorted_candles[-1].get("close")) if sorted_candles else None


def _pnl(price, entry):
    return ((price / entry) - 1) * 100 if price and entry else None


def _alert_window_stats(candles, alert_ts, entry):
    if not candles or not alert_ts or not entry:
        return {}
    future = [
        c for c in candles
        if c.get("time") and _num(c.get("time")) >= alert_ts
    ]
    if not future:
        return {}
    highs = [_num(c.get("high") or c.get("close")) for c in future if _num(c.get("high") or c.get("close"))]
    lows = [_num(c.get("low") or c.get("close")) for c in future if _num(c.get("low") or c.get("close"))]
    return {
        "max_profit": round(_pnl(max(highs), entry) or 0, 2) if highs else None,
        "max_drawdown": round(_pnl(min(lows), entry) or 0, 2) if lows else None,
    }


def _backtest_stats(rows):
    completed = [row for row in rows if row.get("1h") is not None]
    wins = sum(1 for row in completed if _num(row.get("1h")) > 0)
    return {
        "count": len(rows),
        "completed_1h": len(completed),
        "win_rate_1h": round((wins / len(completed)) * 100, 1) if completed else 0,
        "avg_1h": round(sum(_num(row.get("1h")) for row in completed) / len(completed), 2) if completed else 0,
    }


def build_alert_backtests(tokens, raw_alerts, paper_size=100):
    token_by_address = {token.get("address"): token for token in tokens}
    horizons = [
        ("5m", 5 * 60),
        ("15m", 15 * 60),
        ("1h", 60 * 60),
        ("6h", 6 * 60 * 60),
    ]
    rows = []
    completed_1h = []

    for alert in (raw_alerts or [])[:50]:
        address = alert.get("address")
        token = token_by_address.get(address)
        if not token:
            continue
        entry = _num(alert.get("price")) or _num(alert.get("market_cap")) or _num(token.get("price"))
        alert_ts = _parse_iso_time(alert.get("alert_time"))
        candles = token.get("chart_ohlcv") or []
        if not entry or not alert_ts or not candles:
            rows.append({
                "symbol": alert.get("symbol") or token.get("symbol"),
                "address": address,
                "alert_time": alert.get("alert_time"),
                "entry": entry,
                "available": False,
            })
            continue

        result = {
            "symbol": alert.get("symbol") or token.get("symbol"),
            "address": address,
            "alert_time": alert.get("alert_time"),
            "entry": entry,
            "available": True,
            "grade": token.get("signal_grade"),
            "quality": token.get("quality"),
            "risk_score": token.get("risk_score"),
            "hot_score": token.get("hot_score"),
            "ath_market_cap": token.get("ath_market_cap"),
            "drop_from_ath": token.get("drop_from_ath"),
            "liquidity": token.get("liquidity"),
            "volume_24h": token.get("volume_24h"),
            "buys_24h": token.get("buys_24h"),
            "sells_24h": token.get("sells_24h"),
            "url": token.get("url"),
        }
        for label, seconds in horizons:
            price = _candle_price_at_or_after(candles, alert_ts + seconds)
            pnl = _pnl(price, entry)
            result[label] = round(pnl, 2) if pnl is not None else None
        result.update(_alert_window_stats(candles, alert_ts, entry))
        if result.get("1h") is not None:
            completed_1h.append(result["1h"])
        rows.append(result)

    completed_rows = [row for row in rows if row.get("1h") is not None]
    equity = []
    running = 0
    for row in sorted(completed_rows, key=lambda item: str(item.get("alert_time") or "")):
        running += paper_size * _num(row.get("1h")) / 100
        equity.append({
            "time": row.get("alert_time"),
            "symbol": row.get("symbol"),
            "pnl": round(_num(row.get("1h")), 2),
            "equity": round(running, 2),
        })

    base_stats = _backtest_stats(rows)
    recommendations = []
    filters = [
        ("Only ready tokens", lambda row: _num(row.get("ath_market_cap")) >= 100_000 and _num(row.get("drop_from_ath")) >= 70),
        ("Liquidity $5K+", lambda row: _num(row.get("liquidity")) >= 5_000),
        ("Volume $50K+", lambda row: _num(row.get("volume_24h")) >= 50_000),
        ("Risk under 60", lambda row: _num(row.get("risk_score")) < 60),
        ("Grade A/A+", lambda row: row.get("grade") in {"A", "A+"}),
        ("Buyers dominate", lambda row: _num(row.get("buys_24h")) >= _num(row.get("sells_24h"))),
    ]
    for label, fn in filters:
        subset = [row for row in rows if fn(row)]
        stats = _backtest_stats(subset)
        if stats["completed_1h"] >= 3:
            recommendations.append({
                "label": label,
                "count": stats["completed_1h"],
                "win_rate_1h": stats["win_rate_1h"],
                "avg_1h": stats["avg_1h"],
                "edge": round(stats["avg_1h"] - base_stats["avg_1h"], 2),
            })
    recommendations.sort(key=lambda item: (item["edge"], item["win_rate_1h"], item["count"]), reverse=True)

    return {
        **base_stats,
        "rows": rows,
        "equity": equity,
        "best": sorted(completed_rows, key=lambda row: _num(row.get("1h")), reverse=True)[:5],
        "worst": sorted(completed_rows, key=lambda row: _num(row.get("1h")))[:5],
        "recommendations": recommendations[:5],
    }


def build_paper_summary(tokens, alerts, paper_size, journal=None):
    if journal:
        positions = []
        total_pnl = 0
        wins = 0
        closed_1h = []
        for trade in journal[:100]:
            pnl_pct = _num(trade.get("current_pnl"))
            pnl_usd = paper_size * pnl_pct / 100
            total_pnl += pnl_usd
            wins += 1 if pnl_pct > 0 else 0
            if trade.get("pnl_1h") is not None:
                closed_1h.append(_num(trade.get("pnl_1h")))
            positions.append({
                "symbol": trade.get("symbol"),
                "name": trade.get("name"),
                "address": trade.get("address"),
                "entry_time": trade.get("entry_time"),
                "entry": trade.get("entry_price"),
                "current": trade.get("current_price"),
                "pnl_pct": round(pnl_pct, 2),
                "pnl_usd": round(pnl_usd, 2),
                "pnl_1h": trade.get("pnl_1h"),
                "pnl_6h": trade.get("pnl_6h"),
                "status": trade.get("status"),
                "grade": trade.get("grade"),
                "revival_score": trade.get("revival_score"),
                "url": trade.get("url"),
            })
        one_hour_wins = sum(1 for pnl in closed_1h if pnl > 0)
        return {
            "paper_size": paper_size,
            "positions": positions[:40],
            "count": len(positions),
            "wins": wins,
            "win_rate": round((wins / len(positions)) * 100, 1) if positions else 0,
            "total_pnl": round(total_pnl, 2),
            "completed_1h": len(closed_1h),
            "win_rate_1h": round((one_hour_wins / len(closed_1h)) * 100, 1) if closed_1h else 0,
            "avg_1h": round(sum(closed_1h) / len(closed_1h), 2) if closed_1h else 0,
        }

    token_by_address = {token.get("address"): token for token in tokens}
    positions = []
    total_pnl = 0
    wins = 0
    for alert in alerts:
        address = alert.get("address")
        token = token_by_address.get(address)
        if not token:
            continue
        entry = _num(alert.get("price")) or _num(alert.get("market_cap")) or _num(token.get("ath_price"))
        current = _num(token.get("price")) or _num(token.get("market_cap"))
        if not entry or not current:
            continue
        pnl_pct = ((current / entry) - 1) * 100
        pnl_usd = paper_size * pnl_pct / 100
        wins += 1 if pnl_pct > 0 else 0
        total_pnl += pnl_usd
        positions.append({
            "symbol": alert.get("symbol") or token.get("symbol"),
            "address": address,
            "entry": entry,
            "current": current,
            "pnl_pct": round(pnl_pct, 2),
            "pnl_usd": round(pnl_usd, 2),
        })
    return {
        "paper_size": paper_size,
        "positions": positions[:20],
        "count": len(positions),
        "wins": wins,
        "win_rate": round((wins / len(positions)) * 100, 1) if positions else 0,
        "total_pnl": round(total_pnl, 2),
        "completed_1h": 0,
        "win_rate_1h": 0,
        "avg_1h": 0,
    }


def _chart_path_for(address):
    safe = "".join(ch for ch in address if ch.isalnum())[:48] or "chart"
    for name in (f"{safe}_candles.png", f"{safe}.png"):
        path = CHART_DIR / name
        if path.exists():
            return name
    return None


def _compact_candles(candles, limit=80):
    compact = []
    for candle in (candles or [])[-limit:]:
        if not isinstance(candle, dict):
            continue
        compact.append({
            "time": candle.get("time"),
            "open": _num(candle.get("open")),
            "high": _num(candle.get("high")),
            "low": _num(candle.get("low")),
            "close": _num(candle.get("close")),
            "volume": _num(candle.get("volume")),
        })
    return compact


def build_state_payload():
    state = load_state()
    dashboard_settings = {
        **DEFAULT_DASHBOARD_SETTINGS,
        **(state.get("dashboard_settings") or {}),
    }
    token_notes = state.get("token_notes") or {}
    tokens = []
    for address, token in (state.get("monitored_tokens") or {}).items():
        token_address = token.get("address") or address
        item = {
            "address": token_address,
            "symbol": token.get("symbol"),
            "name": token.get("name"),
            "url": token.get("url"),
            "pair_address": token.get("pair_address"),
            "timestamp": token.get("timestamp"),
            "ath_available": token.get("ath_available"),
            "ath_market_cap": token.get("ath_market_cap"),
            "drop_from_ath": token.get("drop_from_ath"),
            "revival_score": token.get("revival_score"),
            "signal_grade": token.get("signal_grade"),
            "signal_reasons": token.get("signal_reasons") or [],
            "price": token.get("price"),
            "market_cap": token.get("market_cap"),
            "volume_1h": token.get("volume_1h"),
            "volume_6h": token.get("volume_6h"),
            "volume_24h": token.get("volume_24h"),
            "price_change_h1": token.get("price_change_h1"),
            "price_change_h6": token.get("price_change_h6"),
            "price_change_h24": token.get("price_change_h24"),
            "liquidity": token.get("liquidity"),
            "buys_24h": token.get("buys_24h"),
            "sells_24h": token.get("sells_24h"),
            "holders": token.get("holders"),
            "largest_whale_percent": token.get("largest_whale_percent"),
            "chart_ohlcv": _compact_candles(token.get("chart_ohlcv")),
        }
        item["ready"] = token_ready(item)
        item["signal_grade"] = token_grade(item)
        item["hot_score"] = token_hot_score(item)
        item["quality"] = token_quality(item)
        item["why"] = token_why(item)
        item["risk_score"], item["risk_reasons"] = token_risk(item)
        item["backtest"] = token_backtest(token)
        item["note"] = token_notes.get(token_address, "")
        chart_name = _chart_path_for(token_address)
        item["local_chart_url"] = f"/charts/{chart_name}" if chart_name else ""
        tokens.append(item)

    grade_rank = {"A+": 4, "A": 3, "B": 2, "C": 1}
    tokens.sort(
        key=lambda item: (
            item.get("ready", False),
            _num(item.get("hot_score")),
            grade_rank.get(item.get("signal_grade"), 0),
            _num(item.get("revival_score")),
            _num(item.get("volume_24h")),
        ),
        reverse=True,
    )

    raw_alerts = state.get("alerts") or []
    paper_journal = state.get("paper_journal") or []
    alerts = []
    for alert in raw_alerts[:60]:
        alerts.append({
            "symbol": alert.get("symbol"),
            "name": alert.get("name"),
            "address": alert.get("address"),
            "alert_time": alert.get("alert_time"),
            "revival_score": alert.get("revival_score"),
            "volume_24h": alert.get("volume_24h"),
            "price": alert.get("price"),
            "market_cap": alert.get("market_cap"),
        })
    paper = build_paper_summary(tokens, alerts, _num(dashboard_settings.get("paper_size")) or 100, paper_journal)
    alert_backtest = build_alert_backtests(tokens, raw_alerts, _num(dashboard_settings.get("paper_size")) or 100)
    return {
        "version": state.get("version"),
        "last_scan_at": state.get("last_scan_at"),
        "last_scan_found": state.get("last_scan_found", 0),
        "last_scan_ready": state.get("last_scan_ready", 0),
        "api_health": state.get("api_health") or {},
        "tokens": tokens,
        "alerts": alerts,
        "settings": dashboard_settings,
        "paper": paper,
        "alert_backtest": alert_backtest,
        "summary": {
            "watchlist": len(tokens),
            "ready": sum(1 for token in tokens if token.get("ready")),
            "strong": sum(1 for token in tokens if token.get("signal_grade") in {"A+", "A"}),
            "with_charts": sum(
                1 for token in tokens
                if token.get("url") or token.get("pair_address") or token.get("local_chart_url") or token.get("chart_ohlcv")
            ),
            "alerts": len(alerts),
            "risk_high": sum(1 for token in tokens if _num(token.get("risk_score")) >= 60),
        },
    }


async def index(_request):
    return web.Response(text=HTML, content_type="text/html")


async def api_state(_request):
    return web.json_response(build_state_payload())


async def api_settings(request):
    if request.method != "GET":
        _check_dashboard_token(request)
    state = load_state()
    if request.method == "GET":
        return web.json_response({
            **DEFAULT_DASHBOARD_SETTINGS,
            **(state.get("dashboard_settings") or {}),
        })

    data = await request.json()
    current = {
        **DEFAULT_DASHBOARD_SETTINGS,
        **(state.get("dashboard_settings") or {}),
    }
    for key in DEFAULT_DASHBOARD_SETTINGS:
        if key in data:
            current[key] = _num(data[key])
    state["dashboard_settings"] = current
    save_state(state)
    return web.json_response(current)


async def api_note(request):
    _check_dashboard_token(request)
    data = await request.json()
    address = "".join(ch for ch in str(data.get("address") or "") if ch.isalnum())
    if not address:
        raise web.HTTPBadRequest(text="Invalid address")
    note = str(data.get("note") or "")[:500]
    state = load_state()
    notes = state.setdefault("token_notes", {})
    if note:
        notes[address] = note
    else:
        notes.pop(address, None)
    save_state(state)
    return web.json_response({"address": address, "note": note})


async def api_action(request):
    _check_dashboard_token(request)
    data = await request.json()
    action_type = str(data.get("type") or "")
    allowed = {"force_scan", "test_alert", "set_paper_size", "mute_token"}
    if action_type not in allowed:
        raise web.HTTPBadRequest(text="Invalid action")
    action = {
        "type": action_type,
        "created_at": datetime.utcnow().isoformat(),
    }
    if action_type == "set_paper_size":
        action["value"] = _num(data.get("value"))
        if action["value"] <= 0:
            raise web.HTTPBadRequest(text="Invalid paper size")
    if action_type == "mute_token":
        address = "".join(ch for ch in str(data.get("address") or "") if ch.isalnum())
        if not address:
            raise web.HTTPBadRequest(text="Invalid address")
        action["address"] = address
    state = load_state()
    actions = state.setdefault("dashboard_actions", [])
    actions.append(action)
    state["dashboard_actions"] = actions[-25:]
    save_state(state)
    return web.json_response({"ok": True, "action": action})


async def api_export(request):
    payload = build_state_payload()
    fmt = request.query.get("fmt", "csv").lower()
    subset = request.query.get("subset", "tokens").lower()

    if subset == "alerts":
        rows = payload["alerts"]
    elif subset == "ready":
        rows = [token for token in payload["tokens"] if token.get("ready")]
    else:
        rows = payload["tokens"]

    if fmt == "json":
        return web.Response(
            text=json.dumps(rows, indent=2, default=str),
            content_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="revival-{subset}.json"'},
        )

    fields = [
        "address", "symbol", "name", "quality", "risk_score", "hot_score",
        "revival_score", "ath_market_cap", "drop_from_ath", "price",
        "volume_24h", "liquidity", "buys_24h", "sells_24h", "why", "note", "url",
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field, "") for field in fields})
    return web.Response(
        text=output.getvalue(),
        content_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="revival-{subset}.csv"'},
    )


async def api_pair(request):
    pair = request.match_info["pair"]
    safe_pair = "".join(ch for ch in pair if ch.isalnum())
    if not safe_pair:
        raise web.HTTPBadRequest(text="Invalid pair")

    url = f"https://api.dexscreener.com/latest/dex/pairs/solana/{safe_pair}"
    async with ClientSession() as session:
        async with session.get(url, timeout=10) as response:
            if response.status != 200:
                raise web.HTTPBadGateway(text=f"DexScreener returned {response.status}")
            data = await response.json()

    pair_data = data.get("pair") or {}
    txns = pair_data.get("txns") or {}
    volume = pair_data.get("volume") or {}
    price_change = pair_data.get("priceChange") or {}
    liquidity = pair_data.get("liquidity") or {}

    h24_txns = txns.get("h24") or {}
    payload = {
        "price": _num(pair_data.get("priceUsd")),
        "market_cap": _num(pair_data.get("marketCap") or pair_data.get("fdv")),
        "liquidity": _num(liquidity.get("usd")),
        "volume_1h": _num(volume.get("h1")),
        "volume_6h": _num(volume.get("h6")),
        "volume_24h": _num(volume.get("h24")),
        "price_change_h1": _num(price_change.get("h1")),
        "price_change_h6": _num(price_change.get("h6")),
        "price_change_h24": _num(price_change.get("h24")),
        "buys_24h": _num(h24_txns.get("buys")),
        "sells_24h": _num(h24_txns.get("sells")),
        "url": pair_data.get("url"),
    }
    payload["hot_score"] = token_hot_score(payload)
    payload["quality"] = token_quality(payload)
    payload["why"] = token_why(payload)
    return web.json_response(payload)


async def api_stream(_request):
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await response.prepare(_request)

    last_payload = ""
    try:
        while True:
            payload = json.dumps(build_state_payload(), separators=(",", ":"))
            try:
                if payload != last_payload:
                    await response.write(f"data: {payload}\n\n".encode())
                    last_payload = payload
                else:
                    await response.write(b": live\n\n")
            except (ConnectionResetError, BrokenPipeError, RuntimeError):
                return response
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        return response


async def chart_file(request):
    name = request.match_info["name"]
    path = (CHART_DIR / name).resolve()
    if CHART_DIR.resolve() not in path.parents or not path.exists():
        raise web.HTTPNotFound()
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return web.FileResponse(
        path,
        headers={
            "Content-Type": content_type,
            "Cache-Control": "no-cache",
        },
    )


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Revival Detector Live</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #07090d;
      --surface: #0c1118;
      --surface-2: #111822;
      --surface-3: #172130;
      --line: #263244;
      --text: #edf3fb;
      --muted: #91a0b4;
      --green: #18c98b;
      --green-soft: rgba(24, 201, 139, .12);
      --red: #ef5350;
      --red-soft: rgba(239, 83, 80, .13);
      --amber: #f3b43f;
      --blue: #58a6ff;
      --violet: #b48cff;
    }

    * { box-sizing: border-box; }
    html, body { min-height: 100%; }
    body {
      margin: 0;
      background:
        linear-gradient(180deg, rgba(17, 24, 34, .78), rgba(7, 9, 13, 0) 260px),
        var(--bg);
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px;
      letter-spacing: 0;
    }

    header {
      height: 68px;
      display: grid;
      grid-template-columns: minmax(220px, 1fr) auto;
      gap: 16px;
      align-items: center;
      padding: 0 20px;
      border-bottom: 1px solid var(--line);
      background: rgba(7, 9, 13, .92);
      backdrop-filter: blur(16px);
      position: sticky;
      top: 0;
      z-index: 10;
    }

    h1, h2, h3, p { margin: 0; }
    h1 { font-size: 18px; font-weight: 760; }
    h2 { font-size: 17px; font-weight: 740; }
    h3 { font-size: 13px; color: var(--muted); font-weight: 650; text-transform: uppercase; }
    a { color: inherit; text-decoration: none; }

    .brand {
      display: flex;
      gap: 12px;
      align-items: center;
      min-width: 0;
    }
    .logo {
      width: 36px;
      height: 36px;
      border: 1px solid rgba(24, 201, 139, .5);
      border-radius: 8px;
      display: grid;
      place-items: center;
      color: var(--green);
      background: radial-gradient(circle at 50% 35%, rgba(24, 201, 139, .24), rgba(17, 24, 34, .95) 70%);
      font-weight: 900;
      font-size: 18px;
    }
    .subline {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
      overflow: hidden;
      white-space: nowrap;
      text-overflow: ellipsis;
    }
    .statusbar {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      flex-wrap: wrap;
    }
    .pill {
      height: 32px;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 0 10px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: rgba(17, 24, 34, .85);
      color: var(--muted);
      font-size: 12px;
      white-space: nowrap;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--red);
      box-shadow: 0 0 0 0 rgba(239, 83, 80, .35);
    }
    .connected .dot {
      background: var(--green);
      animation: pulse 1.6s ease-out infinite;
    }

    .shell {
      display: grid;
      grid-template-columns: minmax(520px, .9fr) minmax(640px, 1.1fr);
      min-height: calc(100vh - 68px);
    }
    main {
      padding: 18px;
      min-width: 0;
    }
    aside {
      min-width: 0;
      border-left: 1px solid var(--line);
      background: rgba(12, 17, 24, .9);
      padding: 18px;
      position: sticky;
      top: 68px;
      height: calc(100vh - 68px);
      overflow: auto;
    }

    .stats {
      display: grid;
      grid-template-columns: repeat(5, minmax(120px, 1fr));
      gap: 10px;
      margin-bottom: 12px;
    }
    .stat {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: linear-gradient(180deg, rgba(23, 33, 48, .78), rgba(12, 17, 24, .92));
      padding: 12px;
      min-height: 74px;
    }
    .stat span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 7px;
    }
    .stat b {
      display: block;
      font-size: 23px;
      line-height: 1;
      font-variant-numeric: tabular-nums;
    }
    .stat small {
      display: block;
      margin-top: 7px;
      color: var(--muted);
      font-size: 11px;
    }

    .toolbar {
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }
    input, select, button {
      height: 34px;
      border: 1px solid var(--line);
      background: var(--surface-2);
      color: var(--text);
      border-radius: 7px;
      padding: 0 10px;
      font: inherit;
      outline: 0;
    }
    input { min-width: min(310px, 100%); }
    button { cursor: pointer; }
    button.active, button:hover {
      border-color: rgba(24, 201, 139, .72);
      color: var(--green);
    }

    .board {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(12, 17, 24, .92);
      overflow: hidden;
    }
    .lab {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(12, 17, 24, .92);
      margin-top: 12px;
      overflow: hidden;
    }
    .lab-head {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: center;
      padding: 12px;
      border-bottom: 1px solid var(--line);
      background: rgba(10, 15, 22, .9);
    }
    .lab-head p {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }
    .lab-controls {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .lab-body {
      display: grid;
      grid-template-columns: minmax(0, 1.1fr) minmax(260px, .9fr);
      gap: 12px;
      padding: 12px;
    }
    .equity-panel,
    .ranking-panel,
    .recommend-panel {
      border: 1px solid rgba(38, 50, 68, .75);
      border-radius: 8px;
      background: rgba(17, 24, 34, .72);
      padding: 10px;
      min-width: 0;
    }
    .equity-chart {
      width: 100%;
      height: 180px;
      display: block;
      margin-top: 8px;
    }
    .backtest-table {
      max-height: 360px;
      overflow: auto;
      border-top: 1px solid rgba(38, 50, 68, .75);
    }
    .backtest-table table {
      min-width: 980px;
    }
    .mini-list {
      display: grid;
      gap: 7px;
      margin-top: 8px;
    }
    .mini-row {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: center;
      border-bottom: 1px solid rgba(38, 50, 68, .55);
      padding-bottom: 7px;
      color: var(--muted);
      font-size: 12px;
    }
    .mini-row b { color: var(--text); }
    .table-wrap { overflow: auto; max-height: calc(100vh - 250px); }
    table {
      width: 100%;
      min-width: 850px;
      border-collapse: collapse;
    }
    th, td {
      padding: 10px;
      border-bottom: 1px solid rgba(38, 50, 68, .8);
      text-align: left;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    th {
      color: var(--muted);
      font-weight: 650;
      font-size: 12px;
      background: #0a0f16;
      position: sticky;
      top: 0;
      z-index: 2;
    }
    tr {
      cursor: pointer;
      transition: background .16s ease, box-shadow .16s ease;
    }
    tr:hover { background: rgba(88, 166, 255, .08); }
    tr.selected {
      background: rgba(24, 201, 139, .08);
      box-shadow: inset 3px 0 0 var(--green);
    }
    tr.is-new {
      animation: rowFlash 2.2s ease-out 1;
    }
    tr.is-watched {
      box-shadow: inset 3px 0 0 var(--blue);
    }
    .token-cell {
      display: grid;
      grid-template-columns: 34px minmax(0, 1fr);
      gap: 10px;
      align-items: center;
    }
    .avatar {
      width: 34px;
      height: 34px;
      border-radius: 8px;
      border: 1px solid var(--line);
      display: grid;
      place-items: center;
      background: var(--surface-3);
      color: var(--green);
      font-weight: 800;
    }
    .token-main {
      min-width: 0;
    }
    .token-name {
      display: block;
      max-width: 260px;
      color: var(--muted);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-size: 12px;
      margin-top: 3px;
    }
    .grade, .status {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 34px;
      height: 23px;
      border-radius: 6px;
      border: 1px solid var(--line);
      background: rgba(23, 33, 48, .9);
      font-weight: 760;
      font-size: 12px;
    }
    .grade.ap, .grade.a { color: var(--green); border-color: rgba(24, 201, 139, .38); }
    .grade.b { color: var(--amber); border-color: rgba(243, 180, 63, .38); }
    .status.ready {
      color: var(--green);
      background: var(--green-soft);
      border-color: rgba(24, 201, 139, .45);
    }
    .status.watch { color: var(--muted); }
    .positive { color: var(--green); }
    .negative { color: var(--red); }
    .muted { color: var(--muted); }
    .why-cell {
      max-width: 260px;
      color: var(--muted);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-size: 12px;
    }
    .spark {
      width: 96px;
      height: 30px;
      display: block;
    }
    .quality {
      display: inline-flex;
      align-items: center;
      height: 23px;
      padding: 0 7px;
      border-radius: 6px;
      border: 1px solid var(--line);
      background: rgba(23, 33, 48, .9);
      font-size: 12px;
      color: var(--muted);
    }
    .quality.send-alert { color: var(--green); border-color: rgba(24, 201, 139, .44); }
    .quality.hot { color: var(--amber); border-color: rgba(243, 180, 63, .44); }
    .quality.high-risk { color: var(--red); border-color: rgba(239, 83, 80, .44); }

    .detail-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
    }
    .detail-title {
      display: flex;
      gap: 10px;
      align-items: center;
      min-width: 0;
    }
    .detail-title h2 {
      overflow: hidden;
      white-space: nowrap;
      text-overflow: ellipsis;
      max-width: 250px;
    }
    .detail-address {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }
    .chart-shell {
      width: 100%;
      min-height: 540px;
      height: min(62vh, 680px);
      border: 1px solid var(--line);
      border-radius: 8px;
      background:
        linear-gradient(rgba(255,255,255,.03) 1px, transparent 1px),
        linear-gradient(90deg, rgba(255,255,255,.03) 1px, transparent 1px),
        #070b10;
      background-size: 100% 25%, 12.5% 100%, auto;
      position: relative;
      overflow: hidden;
      margin-bottom: 12px;
    }
    .live-chart {
      width: 100%;
      height: 100%;
      display: block;
      position: relative;
      z-index: 1;
    }
    .dex-chart {
      width: 100%;
      height: 100%;
      display: block;
      position: relative;
      z-index: 1;
      border: 0;
      background: #070b10;
    }
    .dex-frame-wrap {
      width: 100%;
      height: 100%;
      position: relative;
      z-index: 1;
      overflow: hidden;
      background: #070b10;
      --dex-scale: 1;
      --dex-frame-height: 760px;
    }
    .dex-frame-wrap .dex-chart {
      position: absolute;
      left: 0;
      top: 0;
      width: 920px;
      height: var(--dex-frame-height);
      transform: scale(var(--dex-scale));
      transform-origin: top left;
    }
    .chart-badge {
      position: absolute;
      left: 10px;
      top: 10px;
      z-index: 3;
      height: 24px;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 0 8px;
      border-radius: 6px;
      border: 1px solid rgba(24, 201, 139, .42);
      background: rgba(7, 11, 16, .76);
      color: var(--green);
      font-size: 11px;
      font-weight: 760;
      backdrop-filter: blur(8px);
    }
    .chart-badge::before {
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 10px rgba(24, 201, 139, .9);
    }
    .chart-shell.has-dex .price-line,
    .chart-shell.has-dex .live-sweep {
      display: none;
    }
    .live-sweep {
      position: absolute;
      inset: 0 auto 0 0;
      width: 2px;
      background: linear-gradient(180deg, transparent, rgba(24, 201, 139, .9), transparent);
      box-shadow: 0 0 22px rgba(24, 201, 139, .5);
      z-index: 2;
      animation: sweep 4.5s linear infinite;
      pointer-events: none;
    }
    .price-line {
      position: absolute;
      left: 0;
      right: 0;
      top: 50%;
      height: 1px;
      background: repeating-linear-gradient(90deg, rgba(88,166,255,.55), rgba(88,166,255,.55) 8px, transparent 8px, transparent 14px);
      z-index: 2;
      opacity: .55;
      pointer-events: none;
      animation: breathe 2s ease-in-out infinite;
    }
    .kv {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }
    .kv div {
      border: 1px solid var(--line);
      border-radius: 7px;
      padding: 9px;
      background: rgba(17, 24, 34, .9);
      min-width: 0;
      font-variant-numeric: tabular-nums;
    }
    .kv span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 4px;
    }
    .chart-actions {
      display: flex;
      gap: 8px;
      align-items: center;
      justify-content: flex-end;
      margin: -2px 0 10px;
    }
    .chart-actions button,
    .chart-actions a {
      height: 30px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: var(--surface-2);
      color: var(--text);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 0 9px;
      font-size: 12px;
    }
    body.chart-focus {
      overflow: hidden;
    }
    body.chart-focus .shell {
      grid-template-columns: 1fr;
    }
    body.chart-focus main,
    body.chart-focus .side-section,
    body.chart-focus .kv,
    body.chart-focus .reasons,
    body.chart-focus .links {
      display: none;
    }
    body.chart-focus aside {
      border-left: 0;
      height: calc(100vh - 68px);
      padding: 12px;
    }
    body.chart-focus .chart-shell {
      height: calc(100vh - 158px);
      min-height: 0;
      margin-bottom: 0;
    }
    .reasons {
      color: var(--muted);
      line-height: 1.45;
      margin-bottom: 12px;
      font-size: 12px;
    }
    .links {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-bottom: 18px;
    }
    .links a {
      height: 34px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: var(--surface-2);
      display: grid;
      place-items: center;
      color: var(--text);
      font-size: 12px;
    }
    .links a.buy {
      color: #06100c;
      background: var(--green);
      border-color: var(--green);
      font-weight: 800;
    }
    .token-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }
    .token-actions button {
      min-width: 86px;
    }
    .control-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
    }
    .control-grid label {
      display: grid;
      gap: 4px;
      color: var(--muted);
      font-size: 12px;
    }
    .control-grid input {
      min-width: 0;
      width: 100%;
    }
    .metric-line {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      border-bottom: 1px solid rgba(38, 50, 68, .65);
      padding: 7px 0;
      color: var(--muted);
      font-size: 12px;
    }
    .metric-line b { color: var(--text); }
    textarea.note-box {
      width: 100%;
      min-height: 76px;
      resize: vertical;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: var(--surface-2);
      color: var(--text);
      padding: 8px;
      font: inherit;
      font-size: 12px;
    }
    .export-row {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .side-section {
      border-top: 1px solid var(--line);
      padding-top: 14px;
      margin-top: 14px;
    }
    .feed, .alerts { display: grid; gap: 8px; }
    .feed-item, .alert-item {
      border: 1px solid var(--line);
      border-radius: 7px;
      background: rgba(17, 24, 34, .78);
      padding: 9px;
      color: var(--muted);
      font-size: 12px;
    }
    .feed-item b, .alert-item b { color: var(--text); }
    .feed-item.hot { border-color: rgba(24, 201, 139, .38); background: var(--green-soft); }

    @keyframes pulse {
      0% { box-shadow: 0 0 0 0 rgba(24, 201, 139, .4); }
      100% { box-shadow: 0 0 0 8px rgba(24, 201, 139, 0); }
    }
    @keyframes sweep {
      from { transform: translateX(-4px); }
      to { transform: translateX(760px); }
    }
    @keyframes breathe {
      0%, 100% { opacity: .35; }
      50% { opacity: .75; }
    }
    @keyframes rowFlash {
      0% { background: rgba(24, 201, 139, .3); }
      100% { background: transparent; }
    }

    @media (max-width: 1180px) {
      .shell { grid-template-columns: 1fr; }
      aside {
        position: static;
        height: auto;
        border-left: 0;
        border-top: 1px solid var(--line);
      }
      .chart-shell {
        height: 560px;
        min-height: 480px;
      }
      .kv { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .lab-body { grid-template-columns: 1fr; }
    }
    @media (max-width: 820px) {
      header {
        height: auto;
        grid-template-columns: 1fr;
        padding: 12px;
      }
      .statusbar { justify-content: flex-start; }
      .stats { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
      main, aside { padding: 12px; }
      .table-wrap { max-height: none; }
      .kv { grid-template-columns: 1fr; }
      .links { grid-template-columns: 1fr; }
      .chart-shell {
        height: 500px;
        min-height: 430px;
      }
      .chart-shell.has-dex {
        height: 560px;
      }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="logo">R</div>
      <div>
        <h1>Revival Detector Live</h1>
        <div class="subline" id="meta">Connecting to monitor...</div>
      </div>
    </div>
    <div class="statusbar">
      <div class="pill" id="streamPill"><span class="dot"></span><span id="streamText">offline</span></div>
      <div class="pill">Last scan <b id="lastScan">-</b></div>
      <button id="refresh">Refresh</button>
    </div>
  </header>

  <div class="shell">
    <main>
      <section class="stats">
        <div class="stat"><span>Watchlist</span><b id="statTokens">0</b><small>all monitored tokens</small></div>
        <div class="stat"><span>Ready</span><b id="statReady">0</b><small>ATH 100K+ and drop 70%+</small></div>
        <div class="stat"><span>A / A+</span><b id="statA">0</b><small>strongest signals</small></div>
        <div class="stat"><span>Charts</span><b id="statCharts">0</b><small>local chart attached</small></div>
        <div class="stat"><span>Alerts</span><b id="statAlerts">0</b><small>sent to Telegram</small></div>
      </section>

      <section class="toolbar">
        <input id="search" placeholder="Search symbol, name, address" />
        <select id="grade">
          <option value="">All grades</option>
          <option value="A+">A+</option>
          <option value="A">A</option>
          <option value="B">B</option>
          <option value="C">C</option>
        </select>
        <button id="onlyReady">Ready</button>
        <button id="withCharts">Charts</button>
        <button id="hotOnly">Hot</button>
        <button id="cleanOnly">Clean</button>
        <button id="showIgnored">Ignored</button>
        <button id="clearFilters">Clear</button>
      </section>

      <section class="board">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Token</th>
                <th>Mini</th>
                <th>Grade</th>
                <th>Quality</th>
                <th>Status</th>
                <th>Why</th>
                <th>Hot</th>
                <th>Score</th>
                <th>ATH MC</th>
                <th>Drop</th>
                <th>Vol 24h</th>
                <th>Liq</th>
                <th>B/S</th>
              </tr>
            </thead>
            <tbody id="rows"></tbody>
          </table>
        </div>
      </section>

      <section class="lab">
        <div class="lab-head">
          <div>
            <h3>Alert Lab</h3>
            <p>Backtest алертов, equity curve и правила, которые улучшают сигнал.</p>
          </div>
          <div class="lab-controls">
            <select id="btHorizon">
              <option value="1h">1h PnL</option>
              <option value="5m">5m PnL</option>
              <option value="15m">15m PnL</option>
              <option value="6h">6h PnL</option>
            </select>
            <select id="btFilter">
              <option value="">All alerts</option>
              <option value="ready">Ready only</option>
              <option value="clean">Clean risk</option>
              <option value="liquid">Liquidity $5K+</option>
              <option value="buyers">Buyers dominate</option>
              <option value="grade">Grade A/A+</option>
            </select>
          </div>
        </div>
        <div class="lab-body">
          <div class="equity-panel">
            <div id="btSummary"></div>
            <canvas class="equity-chart" id="equityChart"></canvas>
          </div>
          <div class="recommend-panel">
            <h3>Rule Optimizer</h3>
            <div class="mini-list" id="btRecommendations"></div>
          </div>
          <div class="ranking-panel">
            <h3>Best / Worst</h3>
            <div class="mini-list" id="btRankings"></div>
          </div>
        </div>
        <div class="backtest-table">
          <table>
            <thead>
              <tr>
                <th>Alert</th>
                <th>Entry</th>
                <th>5m</th>
                <th>15m</th>
                <th>1h</th>
                <th>6h</th>
                <th>Max</th>
                <th>DD</th>
                <th>Risk</th>
                <th>ATH</th>
                <th>Liq</th>
                <th>Vol</th>
              </tr>
            </thead>
            <tbody id="btRows"></tbody>
          </table>
        </div>
      </section>
    </main>

    <aside>
      <div id="detail"></div>

      <section class="side-section">
        <h3>Risk / Backtest / Paper</h3>
        <div id="analytics"></div>
      </section>

      <section class="side-section">
        <h3>Alert Backtest</h3>
        <div id="alertBacktest"></div>
      </section>

      <section class="side-section">
        <h3>Paper Journal</h3>
        <div id="paperJournal"></div>
      </section>

      <section class="side-section">
        <h3>Settings</h3>
        <div class="control-grid" id="settingsPanel"></div>
      </section>

      <section class="side-section">
        <h3>Telegram Controls</h3>
        <div class="control-grid" id="telegramControls"></div>
        <div id="controlStatus" class="muted"></div>
      </section>

      <section class="side-section">
        <h3>API Health</h3>
        <div id="apiHealth"></div>
      </section>

      <section class="side-section">
        <h3>Notes</h3>
        <textarea class="note-box" id="tokenNote" placeholder="Token note"></textarea>
        <div class="token-actions"><button id="saveNote" type="button">Save note</button></div>
      </section>

      <section class="side-section">
        <h3>Export</h3>
        <div class="export-row">
          <a href="/api/export?subset=tokens&fmt=csv">Tokens CSV</a>
          <a href="/api/export?subset=ready&fmt=csv">Ready CSV</a>
          <a href="/api/export?subset=alerts&fmt=json">Alerts JSON</a>
        </div>
      </section>

      <section class="side-section">
        <h3>Live Feed</h3>
        <div class="feed" id="feed"></div>
      </section>

      <section class="side-section">
        <h3>Recent Alerts</h3>
        <div class="alerts" id="alerts"></div>
      </section>
    </aside>
  </div>

  <script>
    let state = { tokens: [], alerts: [], summary: {} };
    let selected = null;
    let readyOnly = false;
    let chartsOnly = false;
    let hotOnly = false;
    let cleanOnly = localStorage.getItem('revival.cleanOnly') !== '0';
    let showIgnored = false;
    let watchedTokens = new Set(JSON.parse(localStorage.getItem('revival.watched') || '[]'));
    let ignoredTokens = new Set(JSON.parse(localStorage.getItem('revival.ignored') || '[]'));
    let knownTokens = new Set();
    let newTokens = new Set();
    let feed = [];
    let eventSource = null;
    let chartVersion = Date.now();
    let chartAnimationId = null;
    let btHorizon = '1h';
    let btFilter = '';
    const urlToken = new URLSearchParams(window.location.search).get('token');
    if (urlToken) localStorage.setItem('revival.dashboardToken', urlToken);
    const dashboardToken = localStorage.getItem('revival.dashboardToken') || '';

    const $ = id => document.getElementById(id);
    const gradeClass = grade => String(grade || 'C').toLowerCase().replace('+', 'p');
    const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const shortAddr = a => a ? a.slice(0, 5) + '...' + a.slice(-4) : '';
    const compact = n => {
      n = Number(n || 0);
      if (!n) return 'limited';
      if (n >= 1_000_000_000) return '$' + (n / 1_000_000_000).toFixed(2) + 'B';
      if (n >= 1_000_000) return '$' + (n / 1_000_000).toFixed(2) + 'M';
      if (n >= 1_000) return '$' + Math.round(n / 1_000) + 'K';
      return '$' + n.toFixed(0);
    };
    const pct = n => Number(n || 0) ? Number(n).toFixed(1) + '%' : 'limited';
    const dexChartUrl = token => {
      const raw = token.url || (token.pair_address ? `https://dexscreener.com/solana/${token.pair_address}` : '');
      if (!raw || !raw.includes('dexscreener.com')) return '';
      try {
        const url = new URL(raw);
        url.searchParams.set('embed', '1');
        url.searchParams.set('theme', 'dark');
        url.searchParams.set('trades', '0');
        url.searchParams.set('info', '0');
        return url.toString();
      } catch {
        return '';
      }
    };
    const priceFmt = n => {
      n = Number(n || 0);
      if (!n) return '$0';
      if (n >= 1) return '$' + n.toFixed(2);
      if (n >= 0.01) return '$' + n.toFixed(4);
      return '$' + n.toPrecision(3);
    };
    const qualityClass = value => String(value || '').toLowerCase().replace(/\s+/g, '-');
    const isTrash = token => {
      if (watchedTokens.has(token.address)) return false;
      return Number(token.liquidity || 0) < 2500
        || Number(token.volume_24h || 0) < 5000
        || Number(token.buys_24h || 0) < Number(token.sells_24h || 0) * 0.55;
    };
    const persistSets = () => {
      localStorage.setItem('revival.watched', JSON.stringify([...watchedTokens]));
      localStorage.setItem('revival.ignored', JSON.stringify([...ignoredTokens]));
      localStorage.setItem('revival.cleanOnly', cleanOnly ? '1' : '0');
    };
    const timeAgo = value => {
      if (!value) return '-';
      const then = new Date(value);
      if (Number.isNaN(then.getTime())) return String(value);
      const sec = Math.max(0, Math.floor((Date.now() - then.getTime()) / 1000));
      if (sec < 60) return sec + 's ago';
      const min = Math.floor(sec / 60);
      if (min < 60) return min + 'm ago';
      const hr = Math.floor(min / 60);
      if (hr < 24) return hr + 'h ago';
      return Math.floor(hr / 24) + 'd ago';
    };

    function applyState(next) {
      const incoming = new Set((next.tokens || []).map(t => t.address));
      if (knownTokens.size) {
        for (const token of next.tokens || []) {
          if (!knownTokens.has(token.address)) {
            newTokens.add(token.address);
            feed.unshift({
              type: token.ready ? 'hot' : 'watch',
              symbol: token.symbol || '???',
              text: token.ready ? 'ready signal appeared' : 'new token added',
              score: token.revival_score || 0,
              time: new Date().toLocaleTimeString()
            });
          }
        }
      }
      knownTokens = incoming;
      feed = feed.slice(0, 8);
      state = next;
      chartVersion = Date.now();
      if (!selected || !state.tokens.some(t => t.address === selected)) {
        const preferred = state.tokens.find(t => dexChartUrl(t) || (t.chart_ohlcv || []).length || t.local_chart_url) || state.tokens[0];
        selected = preferred?.address || null;
      }
      render();
      setTimeout(() => {
        newTokens.clear();
        renderRows();
      }, 2400);
    }

    async function load() {
      const res = await fetch('/api/state', { cache: 'no-store' });
      applyState(await res.json());
    }

    function connectStream() {
      if (!window.EventSource) {
        setOffline('polling');
        load();
        setInterval(load, 5000);
        return;
      }

      eventSource = new EventSource('/api/stream');
      eventSource.onopen = () => setOnline();
      eventSource.onmessage = event => {
        setOnline();
        applyState(JSON.parse(event.data));
      };
      eventSource.onerror = () => {
        setOffline('reconnecting');
      };
    }

    function setOnline() {
      $('streamPill').classList.add('connected');
      $('streamText').textContent = 'live stream';
    }

    function setOffline(text) {
      $('streamPill').classList.remove('connected');
      $('streamText').textContent = text || 'offline';
    }

    function filteredTokens() {
      const q = $('search').value.trim().toLowerCase();
      const grade = $('grade').value;
      return (state.tokens || []).filter(t => {
        if (!showIgnored && ignoredTokens.has(t.address)) return false;
        if (showIgnored && !ignoredTokens.has(t.address)) return false;
        if (cleanOnly && isTrash(t)) return false;
        if (hotOnly && !(Number(t.hot_score || 0) >= 110 || t.quality === 'Send alert' || t.quality === 'Hot')) return false;
        if (readyOnly && !t.ready) return false;
        if (chartsOnly && !dexChartUrl(t) && !t.local_chart_url && !(t.chart_ohlcv || []).length) return false;
        if (grade && t.signal_grade !== grade) return false;
        if (q) {
          const hay = [t.symbol, t.name, t.address].join(' ').toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
    }

    function render() {
      const summary = state.summary || {};
      $('meta').textContent = `${state.version || 'local'} · found ${state.last_scan_found || 0}, ready ${state.last_scan_ready || 0}`;
      $('lastScan').textContent = timeAgo(state.last_scan_at);
      $('statTokens').textContent = summary.watchlist ?? state.tokens.length;
      $('statReady').textContent = summary.ready ?? state.tokens.filter(t => t.ready).length;
      $('statA').textContent = summary.strong ?? state.tokens.filter(t => t.signal_grade === 'A+' || t.signal_grade === 'A').length;
      $('statCharts').textContent = summary.with_charts ?? state.tokens.filter(t => dexChartUrl(t) || t.local_chart_url || (t.chart_ohlcv || []).length).length;
      $('statAlerts').textContent = summary.alerts ?? state.alerts.length;
      renderRows();
      renderDetail();
      renderAnalytics();
      renderAlertBacktest();
      renderBacktestLab();
      renderPaperJournal();
      renderSettings();
      renderTelegramControls();
      renderApiHealth();
      renderNote();
      renderFeed();
      renderAlerts();
      drawSparklines();
    }

    function renderRows() {
      const rows = filteredTokens();
      $('rows').innerHTML = rows.map(t => {
        const isSelected = t.address === selected ? 'selected' : '';
        const isNew = newTokens.has(t.address) ? 'is-new' : '';
        const isWatched = watchedTokens.has(t.address) ? 'is-watched' : '';
        const closes = (t.chart_ohlcv || []).map(c => Number(c.close || 0)).filter(Boolean).slice(-32).join(',');
        return `
          <tr class="${isSelected} ${isNew} ${isWatched}" data-address="${esc(t.address)}">
            <td>
              <div class="token-cell">
                <span class="avatar">${esc((t.symbol || '?').slice(0, 1))}</span>
                <span class="token-main">
                  <b>${esc(t.symbol || '???')}</b>
                  <span class="token-name">${esc(t.name || 'Unknown')} · ${shortAddr(t.address)}</span>
                </span>
              </div>
            </td>
            <td><canvas class="spark" width="96" height="30" data-closes="${esc(closes)}"></canvas></td>
            <td><span class="grade ${gradeClass(t.signal_grade)}">${esc(t.signal_grade)}</span></td>
            <td><span class="quality ${qualityClass(t.quality)}">${esc(t.quality || 'Watch')}</span></td>
            <td><span class="status ${t.ready ? 'ready' : 'watch'}">${t.ready ? 'ready' : 'watch'}</span></td>
            <td><div class="why-cell" title="${esc(t.why || '')}">${esc(t.why || '')}</div></td>
            <td>${Number(t.hot_score || 0).toFixed(0)}</td>
            <td>${Number(t.revival_score || 0).toFixed(0)}</td>
            <td>${compact(t.ath_market_cap)}</td>
            <td class="${Number(t.drop_from_ath || 0) >= 70 ? 'positive' : 'muted'}">${pct(t.drop_from_ath)}</td>
            <td>${compact(t.volume_24h)}</td>
            <td>${compact(t.liquidity)}</td>
            <td>${Number(t.buys_24h || 0).toFixed(0)}/${Number(t.sells_24h || 0).toFixed(0)}</td>
          </tr>
        `;
      }).join('') || '<tr><td colspan="9" class="muted">No tokens yet. Run /scan in Telegram.</td></tr>';

      document.querySelectorAll('tr[data-address]').forEach(row => {
        row.onclick = () => {
          selected = row.dataset.address;
          renderRows();
          renderDetail();
          renderAnalytics();
          renderTelegramControls();
          renderNote();
        };
      });
      drawSparklines();
    }

    function drawSparklines() {
      document.querySelectorAll('canvas.spark').forEach(canvas => {
        const values = String(canvas.dataset.closes || '').split(',').map(Number).filter(Boolean);
        const ctx = canvas.getContext('2d');
        const w = canvas.width;
        const h = canvas.height;
        ctx.clearRect(0, 0, w, h);
        if (values.length < 2) {
          ctx.fillStyle = 'rgba(145,160,180,.32)';
          ctx.fillRect(8, h / 2, w - 16, 1);
          return;
        }
        const min = Math.min(...values);
        const max = Math.max(...values);
        const span = Math.max(max - min, max * 0.001, 1e-12);
        ctx.strokeStyle = values[values.length - 1] >= values[0] ? '#18c98b' : '#ef5350';
        ctx.lineWidth = 2;
        ctx.beginPath();
        values.forEach((value, i) => {
          const x = 4 + (w - 8) * i / (values.length - 1);
          const y = 4 + (h - 8) * (1 - (value - min) / span);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      });
    }

    function renderDetail() {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      if (!t) {
        $('detail').innerHTML = '<div class="muted">No token selected.</div>';
        return;
      }
      selected = t.address;
      const candleCount = (t.chart_ohlcv || []).length;
      const dexUrl = dexChartUrl(t);
      const chartMode = dexUrl ? 'DEX live' : (candleCount ? `${candleCount} candles` : 'live estimate');
      const chartMarkup = dexUrl
        ? `<div class="dex-frame-wrap"><iframe class="dex-chart" src="${esc(dexUrl)}" title="${esc(t.symbol || 'token')} DexScreener chart" loading="eager"></iframe></div>`
        : `<canvas class="live-chart" id="liveChart" aria-label="${esc(t.symbol || 'token')} live chart"></canvas>`;
      const reasons = Array.isArray(t.signal_reasons) ? t.signal_reasons.join(', ') : (t.reason || '');

      $('detail').innerHTML = `
        <div class="detail-head">
          <div class="detail-title">
            <span class="avatar">${esc((t.symbol || '?').slice(0, 1))}</span>
            <div>
              <h2>${esc(t.symbol || '???')} <span class="grade ${gradeClass(t.signal_grade)}">${esc(t.signal_grade)}</span></h2>
              <div class="detail-address">${shortAddr(t.address)} · ${esc(t.name || 'Unknown')}</div>
            </div>
          </div>
          <span class="status ${t.ready ? 'ready' : 'watch'}">${t.ready ? 'ready' : 'watch'}</span>
        </div>

        <div class="chart-actions">
          <button id="chartFocus" type="button">${document.body.classList.contains('chart-focus') ? 'Exit focus' : 'Focus chart'}</button>
          ${t.url ? `<a href="${esc(t.url)}" target="_blank">Open DEX</a>` : ''}
        </div>

        <div class="token-actions">
          <button id="watchToken" type="button">${watchedTokens.has(t.address) ? 'Unwatch' : 'Watch'}</button>
          <button id="ignoreToken" type="button">${ignoredTokens.has(t.address) ? 'Unignore' : 'Ignore'}</button>
        </div>

        <div class="chart-shell ${dexUrl ? 'has-dex' : ''}">
          ${chartMarkup}
          <span class="chart-badge">${esc(chartMode)}</span>
          <span class="price-line"></span>
          <span class="live-sweep"></span>
        </div>

        <div class="kv">
          <div><span>Price</span>${priceFmt(t.price)}</div>
          <div><span>1h change</span>${Number(t.price_change_h1 || 0).toFixed(1)}%</div>
          <div><span>ATH MC</span>${compact(t.ath_market_cap)}</div>
          <div><span>Drop from ATH</span>${pct(t.drop_from_ath)}</div>
          <div><span>Volume 24h</span>${compact(t.volume_24h)}</div>
          <div><span>Liquidity</span>${compact(t.liquidity)}</div>
          <div><span>Score</span>${Number(t.revival_score || 0).toFixed(0)}/100</div>
          <div><span>Buys / Sells</span>${Number(t.buys_24h || 0).toFixed(0)} / ${Number(t.sells_24h || 0).toFixed(0)}</div>
          <div><span>Holders</span>${t.holders ?? 'limited'}</div>
          <div><span>Largest whale</span>${pct(t.largest_whale_percent)}</div>
        </div>

        <p class="reasons">${esc(reasons || 'Waiting for stronger revival conditions.')}</p>

        <div class="links">
          ${t.url ? `<a href="${esc(t.url)}" target="_blank">DEX</a>` : `<a href="https://dexscreener.com/solana/${esc(t.address)}" target="_blank">DEX</a>`}
          <a class="buy" href="https://pump.fun/${esc(t.address)}" target="_blank">Buy</a>
          <a href="https://solscan.io/token/${esc(t.address)}" target="_blank">Solscan</a>
        </div>
      `;
      if (dexUrl) {
        if (chartAnimationId) cancelAnimationFrame(chartAnimationId);
        resizeDexFrame();
      } else {
        startLiveChart(t);
      }
      const focusButton = $('chartFocus');
      if (focusButton) {
        focusButton.onclick = () => {
          document.body.classList.toggle('chart-focus');
          focusButton.textContent = document.body.classList.contains('chart-focus') ? 'Exit focus' : 'Focus chart';
        };
      }
      const watchButton = $('watchToken');
      if (watchButton) {
        watchButton.onclick = () => {
          if (watchedTokens.has(t.address)) watchedTokens.delete(t.address);
          else {
            watchedTokens.add(t.address);
            ignoredTokens.delete(t.address);
          }
          persistSets();
          render();
        };
      }
      const ignoreButton = $('ignoreToken');
      if (ignoreButton) {
        ignoreButton.onclick = () => {
          if (ignoredTokens.has(t.address)) ignoredTokens.delete(t.address);
          else {
            ignoredTokens.add(t.address);
            watchedTokens.delete(t.address);
          }
          persistSets();
          render();
        };
      }
      renderAnalytics();
      renderNote();
    }

    function renderAnalytics() {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      const paper = state.paper || {};
      if (!t) {
        $('analytics').innerHTML = '<div class="metric-line">No token selected</div>';
        return;
      }
      const backtest = t.backtest || {};
      const riskReasons = (t.risk_reasons || []).join(', ') || 'no major risk flags';
      $('analytics').innerHTML = `
        <div class="metric-line"><span>Risk score</span><b>${Number(t.risk_score || 0).toFixed(0)}/100</b></div>
        <div class="metric-line"><span>Risk flags</span><b>${esc(riskReasons)}</b></div>
        <div class="metric-line"><span>Backtest PnL</span><b>${backtest.available ? Number(backtest.pnl || 0).toFixed(1) + '%' : 'limited'}</b></div>
        <div class="metric-line"><span>Max profit</span><b>${backtest.available ? Number(backtest.max_profit || 0).toFixed(1) + '%' : 'limited'}</b></div>
        <div class="metric-line"><span>Max drawdown</span><b>${backtest.available ? Number(backtest.max_drawdown || 0).toFixed(1) + '%' : 'limited'}</b></div>
        <div class="metric-line"><span>Paper PnL</span><b>${Number(paper.total_pnl || 0) >= 0 ? '+' : ''}$${Number(paper.total_pnl || 0).toFixed(2)}</b></div>
        <div class="metric-line"><span>Paper win rate</span><b>${Number(paper.win_rate || 0).toFixed(1)}% / ${paper.count || 0} trades</b></div>
      `;
    }

    function pnlText(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return 'limited';
      const n = Number(value);
      return `${n >= 0 ? '+' : ''}${n.toFixed(1)}%`;
    }

    function renderAlertBacktest() {
      const bt = state.alert_backtest || {};
      const rows = bt.rows || [];
      const head = `
        <div class="metric-line"><span>1h win rate</span><b>${Number(bt.win_rate_1h || 0).toFixed(1)}% / ${bt.completed_1h || 0}</b></div>
        <div class="metric-line"><span>Avg 1h PnL</span><b>${pnlText(bt.avg_1h)}</b></div>
      `;
      const body = rows.slice(0, 8).map(row => `
        <div class="alert-item">
          <b>${esc(row.symbol || '???')}</b> · entry ${priceFmt(row.entry)}
          <br>5m ${pnlText(row['5m'])} · 15m ${pnlText(row['15m'])} · 1h ${pnlText(row['1h'])} · 6h ${pnlText(row['6h'])}
        </div>
      `).join('') || '<div class="alert-item">No alert backtest data yet</div>';
      $('alertBacktest').innerHTML = head + body;
    }

    function renderPaperJournal() {
      const paper = state.paper || {};
      const positions = paper.positions || [];
      const head = `
        <div class="metric-line"><span>Open trades</span><b>${paper.count || 0}</b></div>
        <div class="metric-line"><span>Live paper PnL</span><b class="${Number(paper.total_pnl || 0) >= 0 ? 'positive' : 'negative'}">${Number(paper.total_pnl || 0) >= 0 ? '+' : ''}$${Number(paper.total_pnl || 0).toFixed(2)}</b></div>
        <div class="metric-line"><span>1h win rate</span><b>${Number(paper.win_rate_1h || 0).toFixed(1)}% / ${paper.completed_1h || 0}</b></div>
        <div class="metric-line"><span>Avg 1h</span><b class="${Number(paper.avg_1h || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(paper.avg_1h)}</b></div>
      `;
      const body = positions.slice(0, 8).map(trade => `
        <div class="alert-item" data-paper-address="${esc(trade.address || '')}">
          <b>${esc(trade.symbol || '???')}</b> · ${esc(trade.grade || 'C')} · score ${Number(trade.revival_score || 0).toFixed(0)}
          <br>Now <span class="${Number(trade.pnl_pct || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(trade.pnl_pct)}</span>
          · 1h ${pnlText(trade.pnl_1h)} · 6h ${pnlText(trade.pnl_6h)}
          <br><span class="muted">${esc(trade.status || 'open')} · ${esc(trade.entry_time || '')}</span>
        </div>
      `).join('') || '<div class="alert-item">Paper trades appear after new alerts.</div>';
      $('paperJournal').innerHTML = head + body;
      document.querySelectorAll('[data-paper-address]').forEach(row => {
        row.onclick = () => {
          selected = row.dataset.paperAddress;
          renderRows();
          renderDetail();
        };
      });
    }

    function filteredBacktests() {
      const rows = ((state.alert_backtest || {}).rows || []).filter(row => row.available !== false);
      return rows.filter(row => {
        if (btFilter === 'ready') return Number(row.ath_market_cap || 0) >= 100000 && Number(row.drop_from_ath || 0) >= 70;
        if (btFilter === 'clean') return Number(row.risk_score || 0) < 60;
        if (btFilter === 'liquid') return Number(row.liquidity || 0) >= 5000;
        if (btFilter === 'buyers') return Number(row.buys_24h || 0) >= Number(row.sells_24h || 0);
        if (btFilter === 'grade') return row.grade === 'A' || row.grade === 'A+';
        return true;
      });
    }

    function backtestSummary(rows, horizon) {
      const done = rows.filter(row => row[horizon] !== null && row[horizon] !== undefined);
      const wins = done.filter(row => Number(row[horizon]) > 0).length;
      const avg = done.length ? done.reduce((sum, row) => sum + Number(row[horizon] || 0), 0) / done.length : 0;
      const best = done.length ? Math.max(...done.map(row => Number(row[horizon] || 0))) : 0;
      const worst = done.length ? Math.min(...done.map(row => Number(row[horizon] || 0))) : 0;
      return { done, wins, avg, best, worst, winRate: done.length ? wins / done.length * 100 : 0 };
    }

    function renderBacktestLab() {
      const rows = filteredBacktests();
      const summary = backtestSummary(rows, btHorizon);
      $('btSummary').innerHTML = `
        <div class="metric-line"><span>Trades</span><b>${summary.done.length} / ${rows.length}</b></div>
        <div class="metric-line"><span>Win rate</span><b>${summary.winRate.toFixed(1)}%</b></div>
        <div class="metric-line"><span>Avg ${esc(btHorizon)}</span><b class="${summary.avg >= 0 ? 'positive' : 'negative'}">${pnlText(summary.avg)}</b></div>
        <div class="metric-line"><span>Best / Worst</span><b>${pnlText(summary.best)} / ${pnlText(summary.worst)}</b></div>
      `;

      const sorted = [...summary.done].sort((a, b) => String(a.alert_time || '').localeCompare(String(b.alert_time || '')));
      drawEquity(sorted, btHorizon);

      const recs = (state.alert_backtest || {}).recommendations || [];
      $('btRecommendations').innerHTML = recs.map(item => `
        <div class="mini-row">
          <span><b>${esc(item.label)}</b><br>${item.count} checked · edge ${pnlText(item.edge)}</span>
          <span class="${Number(item.avg_1h || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(item.avg_1h)}<br>${Number(item.win_rate_1h || 0).toFixed(0)}%</span>
        </div>
      `).join('') || '<div class="mini-row"><span>Нужно больше алертов для рекомендаций</span><span>limited</span></div>';

      const best = [...summary.done].sort((a, b) => Number(b[btHorizon] || 0) - Number(a[btHorizon] || 0)).slice(0, 3);
      const worst = [...summary.done].sort((a, b) => Number(a[btHorizon] || 0) - Number(b[btHorizon] || 0)).slice(0, 3);
      $('btRankings').innerHTML = `
        ${best.map(row => `<div class="mini-row"><span><b>${esc(row.symbol || '???')}</b><br>${esc(row.alert_time || '')}</span><span class="positive">${pnlText(row[btHorizon])}</span></div>`).join('')}
        ${worst.map(row => `<div class="mini-row"><span><b>${esc(row.symbol || '???')}</b><br>${esc(row.alert_time || '')}</span><span class="negative">${pnlText(row[btHorizon])}</span></div>`).join('')}
      ` || '<div class="mini-row"><span>Пока нет сделок</span><span>limited</span></div>';

      $('btRows').innerHTML = rows.slice(0, 80).map(row => {
        const horizonValue = Number(row[btHorizon] || 0);
        return `
          <tr data-address="${esc(row.address || '')}">
            <td><b>${esc(row.symbol || '???')}</b><br><span class="muted">${esc(row.alert_time || '')}</span></td>
            <td>${priceFmt(row.entry)}</td>
            <td class="${Number(row['5m'] || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(row['5m'])}</td>
            <td class="${Number(row['15m'] || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(row['15m'])}</td>
            <td class="${Number(row['1h'] || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(row['1h'])}</td>
            <td class="${Number(row['6h'] || 0) >= 0 ? 'positive' : 'negative'}">${pnlText(row['6h'])}</td>
            <td class="positive">${pnlText(row.max_profit)}</td>
            <td class="negative">${pnlText(row.max_drawdown)}</td>
            <td>${Number(row.risk_score || 0).toFixed(0)}</td>
            <td>${compact(row.ath_market_cap)}</td>
            <td>${compact(row.liquidity)}</td>
            <td>${compact(row.volume_24h)}</td>
          </tr>
        `;
      }).join('') || '<tr><td colspan="12" class="muted">No alert backtest data yet</td></tr>';

      document.querySelectorAll('#btRows tr[data-address]').forEach(row => {
        row.onclick = () => {
          selected = row.dataset.address;
          renderRows();
          renderDetail();
          renderTelegramControls();
        };
      });
    }

    function drawEquity(rows, horizon) {
      const canvas = $('equityChart');
      if (!canvas) return;
      const box = canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const width = Math.max(320, Math.floor(box.width));
      const height = Math.max(160, Math.floor(box.height));
      if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
        canvas.width = Math.floor(width * dpr);
        canvas.height = Math.floor(height * dpr);
      }
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);
      ctx.fillStyle = 'rgba(7, 11, 16, .72)';
      ctx.fillRect(0, 0, width, height);
      ctx.strokeStyle = 'rgba(145, 160, 180, .14)';
      for (let i = 1; i < 4; i++) {
        const y = height * i / 4;
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(width, y);
        ctx.stroke();
      }
      if (!rows.length) {
        ctx.fillStyle = 'rgba(145, 160, 180, .9)';
        ctx.fillText('Waiting for alert history', 12, 26);
        return;
      }
      let running = 0;
      const values = rows.map(row => {
        running += Number(row[horizon] || 0);
        return running;
      });
      const min = Math.min(0, ...values);
      const max = Math.max(0, ...values);
      const span = Math.max(max - min, 1);
      const xFor = i => values.length === 1 ? 10 : 10 + (width - 20) * i / (values.length - 1);
      const yFor = value => 12 + (height - 28) * (1 - (value - min) / span);
      const zeroY = yFor(0);
      ctx.strokeStyle = 'rgba(145, 160, 180, .3)';
      ctx.beginPath();
      ctx.moveTo(0, zeroY);
      ctx.lineTo(width, zeroY);
      ctx.stroke();
      ctx.strokeStyle = values[values.length - 1] >= 0 ? '#18c98b' : '#ef5350';
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      values.forEach((value, i) => {
        const x = xFor(i);
        const y = yFor(value);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.fillStyle = '#edf3fb';
      ctx.font = '12px ui-sans-serif, system-ui, sans-serif';
      ctx.fillText(`Cumulative ${horizon}: ${pnlText(values[values.length - 1])}`, 12, 22);
    }

    function renderSettings() {
      const s = state.settings || {};
      const fields = [
        ['min_ath', 'Min ATH'],
        ['min_drop', 'Min drop'],
        ['min_liquidity', 'Min liquidity'],
        ['min_volume', 'Min volume'],
        ['min_buy_ratio', 'Min buy ratio'],
        ['paper_size', 'Paper size']
      ];
      $('settingsPanel').innerHTML = fields.map(([key, label]) => `
        <label>${label}<input data-setting="${key}" value="${esc(s[key] ?? '')}" /></label>
      `).join('') + '<button id="saveSettings" type="button">Save settings</button>';
      const button = $('saveSettings');
      if (button) {
        button.onclick = async () => {
          const data = {};
          document.querySelectorAll('[data-setting]').forEach(input => {
            data[input.dataset.setting] = input.value;
          });
          const res = await fetch('/api/settings', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-Dashboard-Token': dashboardToken},
            body: JSON.stringify(data)
          });
          state.settings = await res.json();
          renderSettings();
        };
      }
    }

    async function queueAction(type, extra = {}) {
      const res = await fetch('/api/action', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Dashboard-Token': dashboardToken},
        body: JSON.stringify({type, ...extra})
      });
      if (!res.ok) {
        $('controlStatus').textContent = 'Action failed';
        return;
      }
      $('controlStatus').textContent = 'Queued for bot';
      setTimeout(() => $('controlStatus').textContent = '', 2400);
    }

    function renderTelegramControls() {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      const paperSize = (state.settings || {}).paper_size || 1000;
      $('telegramControls').innerHTML = `
        <button id="forceScan" type="button">Force scan</button>
        <button id="sendTestAlert" type="button">Test alert</button>
        <label>Paper size<input id="dashPaperSize" value="${esc(paperSize)}" /></label>
        <button id="savePaperSizeAction" type="button">Set paper</button>
        <button id="muteSelected" type="button"${t ? '' : ' disabled'}>Mute selected</button>
      `;
      $('forceScan').onclick = () => queueAction('force_scan');
      $('sendTestAlert').onclick = () => queueAction('test_alert');
      $('savePaperSizeAction').onclick = () => queueAction('set_paper_size', {value: $('dashPaperSize').value});
      $('muteSelected').onclick = () => {
        const token = state.tokens.find(x => x.address === selected) || state.tokens[0];
        if (token) queueAction('mute_token', {address: token.address});
      };
    }

    function renderApiHealth() {
      const health = state.api_health || {};
      const entries = Object.entries(health);
      $('apiHealth').innerHTML = entries.map(([source, item]) => `
        <div class="metric-line">
          <span>${esc(source)}</span>
          <b class="${item.ok === false ? 'negative' : 'positive'}">${item.ok === false ? 'degraded' : 'ok'} · ${Number(item.errors || 0)} errors</b>
        </div>
        ${item.last_error ? `<div class="alert-item">${esc(item.last_error)}</div>` : ''}
      `).join('') || '<div class="alert-item">No API health data yet</div>';
    }

    function renderNote() {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      const box = $('tokenNote');
      if (!box || !t) return;
      if (document.activeElement !== box) box.value = t.note || '';
    }

    async function refreshSelectedToken() {
      const token = state.tokens.find(t => t.address === selected);
      if (!token || !token.pair_address) return;
      try {
        const res = await fetch(`/api/pair/${encodeURIComponent(token.pair_address)}`, { cache: 'no-store' });
        if (!res.ok) return;
        const fresh = await res.json();
        for (const key of ['price', 'market_cap', 'liquidity', 'volume_1h', 'volume_6h', 'volume_24h', 'price_change_h1', 'price_change_h6', 'price_change_h24', 'buys_24h', 'sells_24h', 'url']) {
          if (fresh[key] !== undefined && fresh[key] !== null) token[key] = fresh[key];
        }
        token.hot_score = Math.max(Number(token.hot_score || 0), Number(fresh.hot_score || 0));
        if (!token.why) token.why = fresh.why;
        if (!token.quality || token.quality === 'Watch') token.quality = fresh.quality;
        renderRows();
        renderDetail();
      } catch {
      }
    }

    function resizeDexFrame() {
      const wrap = document.querySelector('.dex-frame-wrap');
      if (!wrap) return;
      const targetWidth = 920;
      const width = Math.max(260, wrap.getBoundingClientRect().width);
      const height = Math.max(420, wrap.getBoundingClientRect().height);
      const scale = Math.min(1, width / targetWidth);
      wrap.style.setProperty('--dex-scale', String(scale));
      wrap.style.setProperty('--dex-frame-height', `${Math.ceil(height / scale)}px`);
    }

    function makeFallbackCandles(token) {
      const base = Number(token.price || token.market_cap || token.ath_market_cap || 1);
      const seedText = String(token.address || token.symbol || 'revival');
      let seed = 0;
      for (let i = 0; i < seedText.length; i++) seed = (seed * 31 + seedText.charCodeAt(i)) >>> 0;
      const candles = [];
      let close = Math.max(base, 0.000001);
      for (let i = 0; i < 48; i++) {
        seed = (1664525 * seed + 1013904223) >>> 0;
        const wave = Math.sin((i + (seed % 17)) / 4) * 0.028;
        const drift = ((seed % 1000) / 1000 - 0.5) * 0.035;
        const open = close;
        close = Math.max(open * (1 + wave + drift), base * 0.12);
        const high = Math.max(open, close) * (1 + 0.018 + ((seed % 37) / 1000));
        const low = Math.min(open, close) * (1 - 0.018 - ((seed % 29) / 1000));
        candles.push({ open, high, low, close, volume: Number(token.volume_1h || token.volume_24h || 1) * (0.25 + (seed % 100) / 90) });
      }
      return candles;
    }

    function startLiveChart(token) {
      if (chartAnimationId) cancelAnimationFrame(chartAnimationId);
      const canvas = $('liveChart');
      if (!canvas) return;
      const sourceCandles = (token.chart_ohlcv || []).filter(c => Number(c.close) > 0);
      const baseCandles = sourceCandles.length >= 2 ? sourceCandles : makeFallbackCandles(token);
      const startedAt = performance.now();

      const draw = now => {
        const box = canvas.getBoundingClientRect();
        const dpr = window.devicePixelRatio || 1;
        const width = Math.max(320, Math.floor(box.width));
        const height = Math.max(190, Math.floor(box.height));
        if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
          canvas.width = Math.floor(width * dpr);
          canvas.height = Math.floor(height * dpr);
        }

        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, width, height);

        const candles = baseCandles.map(c => ({ ...c }));
        const last = candles[candles.length - 1];
        const liveWave = Math.sin((now - startedAt) / 620) * 0.012;
        const livePulse = Math.sin((now - startedAt) / 260) * 0.006;
        last.close = Math.max(last.close * (1 + liveWave), 0.00000001);
        last.high = Math.max(last.high, last.close * (1 + Math.abs(livePulse)));
        last.low = Math.min(last.low, last.close * (1 - Math.abs(livePulse)));
        last.volume = Math.max(Number(last.volume || 0), Number(token.volume_1h || token.volume_24h || 1) * (1 + Math.abs(liveWave) * 8));

        const pad = { left: 10, right: 54, top: 34, bottom: 42 };
        const chartH = height - pad.top - pad.bottom;
        const volH = Math.max(30, chartH * 0.2);
        const priceH = chartH - volH - 8;
        const highs = candles.map(c => Number(c.high || c.close || 0));
        const lows = candles.map(c => Number(c.low || c.close || 0));
        let max = Math.max(...highs);
        let min = Math.min(...lows);
        if (!Number.isFinite(max) || !Number.isFinite(min) || max <= min) {
          max = 1;
          min = 0;
        }
        const spread = max - min;
        max += spread * 0.08;
        min -= spread * 0.08;
        const xStep = (width - pad.left - pad.right) / Math.max(candles.length, 1);
        const candleW = Math.max(3, Math.min(10, xStep * 0.58));
        const y = price => pad.top + (max - price) / (max - min) * priceH;
        const volMax = Math.max(...candles.map(c => Number(c.volume || 0)), 1);

        ctx.strokeStyle = 'rgba(145, 160, 180, .13)';
        ctx.lineWidth = 1;
        for (let i = 0; i < 5; i++) {
          const yy = pad.top + (priceH / 4) * i;
          ctx.beginPath();
          ctx.moveTo(pad.left, yy);
          ctx.lineTo(width - pad.right + 16, yy);
          ctx.stroke();
        }

        candles.forEach((c, i) => {
          const x = pad.left + xStep * i + xStep / 2;
          const open = Number(c.open || c.close || 0);
          const close = Number(c.close || open);
          const high = Number(c.high || Math.max(open, close));
          const low = Number(c.low || Math.min(open, close));
          const up = close >= open;
          const color = up ? '#18c98b' : '#ef5350';
          const bodyTop = y(Math.max(open, close));
          const bodyBottom = y(Math.min(open, close));

          ctx.strokeStyle = color;
          ctx.fillStyle = color;
          ctx.globalAlpha = i === candles.length - 1 ? 1 : .86;
          ctx.beginPath();
          ctx.moveTo(x, y(high));
          ctx.lineTo(x, y(low));
          ctx.stroke();
          ctx.fillRect(x - candleW / 2, bodyTop, candleW, Math.max(2, bodyBottom - bodyTop));

          const volHeight = Number(c.volume || 0) / volMax * volH;
          ctx.globalAlpha = up ? .25 : .22;
          ctx.fillRect(x - candleW / 2, height - pad.bottom - volHeight, candleW, volHeight);
        });
        ctx.globalAlpha = 1;

        const lastY = y(last.close);
        ctx.strokeStyle = 'rgba(88, 166, 255, .82)';
        ctx.setLineDash([6, 6]);
        ctx.beginPath();
        ctx.moveTo(pad.left, lastY);
        ctx.lineTo(width - pad.right + 16, lastY);
        ctx.stroke();
        ctx.setLineDash([]);

        ctx.fillStyle = 'rgba(88, 166, 255, .16)';
        ctx.beginPath();
        ctx.arc(width - pad.right + 16, lastY, 12 + Math.sin(now / 220) * 2, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#58a6ff';
        ctx.beginPath();
        ctx.arc(width - pad.right + 16, lastY, 4, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = '#edf3fb';
        ctx.font = '12px ui-sans-serif, system-ui, sans-serif';
        ctx.textAlign = 'right';
        ctx.fillText(priceFmt(last.close), width - 8, Math.max(44, Math.min(height - 48, lastY + 4)));
        ctx.fillStyle = 'rgba(145, 160, 180, .9)';
        ctx.textAlign = 'left';
        ctx.fillText(`${token.symbol || 'TOKEN'} live`, 12, 22);

        chartAnimationId = requestAnimationFrame(draw);
      };
      chartAnimationId = requestAnimationFrame(draw);
    }

    function renderFeed() {
      const live = feed.length ? feed : (state.tokens || []).slice(0, 6).map(t => ({
        type: t.ready ? 'hot' : 'watch',
        symbol: t.symbol || '???',
        text: t.ready ? 'ready on watchlist' : 'being monitored',
        score: t.revival_score || 0,
        time: timeAgo(state.last_scan_at)
      }));
      $('feed').innerHTML = live.map(item => `
        <div class="feed-item ${item.type === 'hot' ? 'hot' : ''}">
          <b>${esc(item.symbol)}</b> · ${esc(item.text)}
          <br>score ${Number(item.score || 0).toFixed(0)} · ${esc(item.time || '')}
        </div>
      `).join('') || '<div class="feed-item">Waiting for tokens...</div>';
    }

    function renderAlerts() {
      $('alerts').innerHTML = (state.alerts || []).slice(0, 10).map(a => `
        <div class="alert-item">
          <b>${esc(a.symbol || '???')}</b> · score ${Number(a.revival_score || 0).toFixed(0)}
          <br>${compact(a.volume_24h)} · ${esc(a.alert_time || '')}
        </div>
      `).join('') || '<div class="alert-item">No alerts yet</div>';
    }

    $('refresh').onclick = load;
    $('search').oninput = render;
    $('grade').onchange = render;
    $('btHorizon').onchange = event => {
      btHorizon = event.target.value;
      renderBacktestLab();
    };
    $('btFilter').onchange = event => {
      btFilter = event.target.value;
      renderBacktestLab();
    };
    $('onlyReady').onclick = () => {
      readyOnly = !readyOnly;
      $('onlyReady').classList.toggle('active', readyOnly);
      render();
    };
    $('withCharts').onclick = () => {
      chartsOnly = !chartsOnly;
      $('withCharts').classList.toggle('active', chartsOnly);
      render();
    };
    $('hotOnly').onclick = () => {
      hotOnly = !hotOnly;
      $('hotOnly').classList.toggle('active', hotOnly);
      render();
    };
    $('cleanOnly').classList.toggle('active', cleanOnly);
    $('cleanOnly').onclick = () => {
      cleanOnly = !cleanOnly;
      $('cleanOnly').classList.toggle('active', cleanOnly);
      persistSets();
      render();
    };
    $('showIgnored').onclick = () => {
      showIgnored = !showIgnored;
      $('showIgnored').classList.toggle('active', showIgnored);
      render();
    };
    $('clearFilters').onclick = () => {
      $('search').value = '';
      $('grade').value = '';
      readyOnly = false;
      chartsOnly = false;
      hotOnly = false;
      showIgnored = false;
      $('onlyReady').classList.remove('active');
      $('withCharts').classList.remove('active');
      $('hotOnly').classList.remove('active');
      $('showIgnored').classList.remove('active');
      render();
    };
    $('saveNote').onclick = async () => {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      if (!t) return;
      const note = $('tokenNote').value;
      const res = await fetch('/api/note', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Dashboard-Token': dashboardToken},
        body: JSON.stringify({address: t.address, note})
      });
      const saved = await res.json();
      t.note = saved.note;
      renderRows();
      renderNote();
    };
    window.addEventListener('resize', resizeDexFrame);

    connectStream();
    load();
    setInterval(refreshSelectedToken, 15000);
  </script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    args = parser.parse_args()

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_route("*", "/api/settings", api_settings)
    app.router.add_post("/api/note", api_note)
    app.router.add_post("/api/action", api_action)
    app.router.add_get("/api/export", api_export)
    app.router.add_get("/api/pair/{pair}", api_pair)
    app.router.add_get("/api/stream", api_stream)
    app.router.add_get("/charts/{name}", chart_file)
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
