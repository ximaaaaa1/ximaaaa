#!/usr/bin/env python3
"""Dependency-free candlestick PNG renderer."""

import math
import struct
import zlib
from pathlib import Path
from typing import Dict, List, Optional


Color = tuple[int, int, int]


class Canvas:
    def __init__(self, width: int, height: int, background: Color):
        self.width = width
        self.height = height
        self.pixels = bytearray(background * (width * height))

    def set_pixel(self, x: int, y: int, color: Color):
        if 0 <= x < self.width and 0 <= y < self.height:
            idx = (y * self.width + x) * 3
            self.pixels[idx:idx + 3] = bytes(color)

    def line(self, x1: int, y1: int, x2: int, y2: int, color: Color):
        dx = abs(x2 - x1)
        dy = -abs(y2 - y1)
        sx = 1 if x1 < x2 else -1
        sy = 1 if y1 < y2 else -1
        err = dx + dy
        while True:
            self.set_pixel(x1, y1, color)
            if x1 == x2 and y1 == y2:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x1 += sx
            if e2 <= dx:
                err += dx
                y1 += sy

    def rect(self, x1: int, y1: int, x2: int, y2: int, color: Color, fill: bool = True):
        x1, x2 = sorted((max(0, x1), min(self.width - 1, x2)))
        y1, y2 = sorted((max(0, y1), min(self.height - 1, y2)))
        if fill:
            for y in range(y1, y2 + 1):
                start = (y * self.width + x1) * 3
                end = (y * self.width + x2 + 1) * 3
                self.pixels[start:end] = bytes(color) * (x2 - x1 + 1)
            return

        self.line(x1, y1, x2, y1, color)
        self.line(x1, y2, x2, y2, color)
        self.line(x1, y1, x1, y2, color)
        self.line(x2, y1, x2, y2, color)

    def text(self, x: int, y: int, text: str, color: Color, scale: int = 2):
        cursor = x
        for ch in text.upper():
            if ch == " ":
                cursor += 4 * scale
                continue
            glyph = FONT.get(ch, FONT.get("?"))
            if not glyph:
                cursor += 4 * scale
                continue
            for row_idx, row in enumerate(glyph):
                for col_idx, bit in enumerate(row):
                    if bit == "1":
                        self.rect(
                            cursor + col_idx * scale,
                            y + row_idx * scale,
                            cursor + (col_idx + 1) * scale - 1,
                            y + (row_idx + 1) * scale - 1,
                            color,
                        )
            cursor += (len(glyph[0]) + 1) * scale

    def write_png(self, path: Path):
        raw = bytearray()
        row_bytes = self.width * 3
        for y in range(self.height):
            raw.append(0)
            start = y * row_bytes
            raw.extend(self.pixels[start:start + row_bytes])

        def chunk(kind: bytes, data: bytes) -> bytes:
            return (
                struct.pack(">I", len(data))
                + kind
                + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            )

        png = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b"")
        )
        path.write_bytes(png)


def render_candlestick_chart(
    token: Dict,
    ohlcv: List[Dict],
    output_path: str,
    width: int = 1200,
    height: int = 720,
) -> Optional[Path]:
    candles = [
        {
            "open": _num(item.get("open")),
            "high": _num(item.get("high")),
            "low": _num(item.get("low")),
            "close": _num(item.get("close")),
            "volume": _num(item.get("volume")),
        }
        for item in ohlcv[-120:]
    ]
    candles = [item for item in candles if item["high"] > 0 and item["low"] > 0]
    if len(candles) < 2:
        return None

    bg = (8, 13, 23)
    panel = (12, 19, 32)
    grid = (35, 48, 69)
    green = (22, 199, 132)
    red = (248, 81, 73)
    muted = (86, 103, 132)

    canvas = Canvas(width, height, bg)
    margin_l, margin_t, margin_r, margin_b = 64, 86, 34, 74
    chart_h = int((height - margin_t - margin_b) * 0.74)
    volume_h = height - margin_t - margin_b - chart_h - 28
    chart_top = margin_t
    chart_bottom = chart_top + chart_h
    volume_top = chart_bottom + 28
    volume_bottom = height - margin_b
    chart_left = margin_l
    chart_right = width - margin_r

    canvas.rect(0, 0, width - 1, height - 1, bg)
    symbol = str(token.get("symbol") or token.get("name") or "TOKEN")[:12]
    grade = str(token.get("signal_grade") or "")
    header = f"{symbol} {grade}".strip()
    stats = (
        f"ATH { _money(token.get('ath_market_cap')) }  "
        f"DROP { _pct(token.get('drop_from_ath')) }  "
        f"VOL { _money(token.get('volume_24h')) }  "
        f"B/S {int(_num(token.get('buys_24h'))):d}/{int(_num(token.get('sells_24h'))):d}"
    )
    canvas.text(chart_left, 22, header, (226, 232, 240), scale=3)
    canvas.text(chart_left, 56, stats, (148, 163, 184), scale=2)
    canvas.rect(chart_left, chart_top, chart_right, chart_bottom, panel)
    canvas.rect(chart_left, volume_top, chart_right, volume_bottom, panel)

    for i in range(6):
        y = chart_top + int(i * chart_h / 5)
        canvas.line(chart_left, y, chart_right, y, grid)
    for i in range(8):
        x = chart_left + int(i * (chart_right - chart_left) / 7)
        canvas.line(x, chart_top, x, chart_bottom, grid)
        canvas.line(x, volume_top, x, volume_bottom, grid)

    high = max(item["high"] for item in candles)
    low = min(item["low"] for item in candles)
    if math.isclose(high, low):
        high *= 1.05
        low *= 0.95
    pad = (high - low) * 0.08
    high += pad
    low = max(0, low - pad)
    if max(item["volume"] for item in candles) <= 0:
        for item in candles:
            item["volume"] = max(item["high"] - item["low"], abs(item["close"] - item["open"]))
    max_volume = max(item["volume"] for item in candles) or 1

    def price_y(price: float) -> int:
        return chart_bottom - int((price - low) / (high - low) * chart_h)

    count = len(candles)
    spacing = (chart_right - chart_left) / count
    body_w = max(3, int(spacing * 0.58))

    prev_close = candles[0]["open"]
    for idx, item in enumerate(candles):
        x = int(chart_left + spacing * idx + spacing / 2)
        color = green if item["close"] >= item["open"] else red
        if item["close"] == item["open"]:
            color = green if item["close"] >= prev_close else red

        y_high = price_y(item["high"])
        y_low = price_y(item["low"])
        y_open = price_y(item["open"])
        y_close = price_y(item["close"])
        canvas.line(x, y_high, x, y_low, color)
        top, bottom = sorted((y_open, y_close))
        if bottom - top < 2:
            bottom = top + 2
        canvas.rect(x - body_w // 2, top, x + body_w // 2, bottom, color)

        vol_h = int((item["volume"] / max_volume) * volume_h)
        vol_color = _blend(color, panel, 0.55)
        canvas.rect(
            x - body_w // 2,
            volume_bottom - vol_h,
            x + body_w // 2,
            volume_bottom,
            vol_color,
        )
        prev_close = item["close"]

    last_price = candles[-1]["close"]
    y_last = price_y(last_price)
    for x in range(chart_left, chart_right, 14):
        canvas.line(x, y_last, min(x + 7, chart_right), y_last, (92, 141, 255))

    canvas.rect(chart_left, chart_top, chart_right, chart_bottom, muted, fill=False)
    canvas.rect(chart_left, volume_top, chart_right, volume_bottom, muted, fill=False)

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.write_png(output)
    return output


def render_pnl_card(
    trade: Dict,
    paper_size: float,
    horizon: str,
    output_path: str,
    width: int = 1000,
    height: int = 560,
) -> Optional[Path]:
    bg = (8, 13, 23)
    panel = (12, 19, 32)
    grid = (35, 48, 69)
    green = (22, 199, 132)
    red = (248, 81, 73)
    text = (226, 232, 240)
    muted = (148, 163, 184)

    pnl_pct = _num(trade.get(f"pnl_{horizon}") if trade.get(f"pnl_{horizon}") is not None else trade.get("current_pnl"))
    pnl_usd = paper_size * pnl_pct / 100
    color = green if pnl_pct >= 0 else red
    symbol = str(trade.get("symbol") or "TOKEN")[:14]
    grade = str(trade.get("grade") or "C")

    canvas = Canvas(width, height, bg)
    canvas.rect(0, 0, width - 1, height - 1, bg)
    canvas.rect(44, 42, width - 45, height - 43, panel)
    canvas.rect(44, 42, width - 45, height - 43, grid, fill=False)

    canvas.text(72, 72, "REVIVAL DETECTOR PAPER", muted, scale=2)
    canvas.text(72, 116, f"{symbol} {grade}", text, scale=4)
    canvas.text(72, 174, f"{horizon.upper()} RESULT", muted, scale=2)
    canvas.text(72, 214, f"{pnl_pct:+.1f}%", color, scale=7)
    canvas.text(72, 304, f"{pnl_usd:+.2f} USD", color, scale=4)

    canvas.text(72, 372, f"SIZE {_money_compact(paper_size)}", text, scale=2)
    canvas.text(72, 406, f"ENTRY {_price(trade.get('entry_price'))}", muted, scale=2)
    canvas.text(72, 440, f"ATH {_money_compact(trade.get('ath_market_cap'))}  DROP {_pct(trade.get('drop_from_ath'))}", muted, scale=2)
    canvas.text(72, 474, f"VOL {_money_compact(trade.get('volume_24h'))}  LIQ {_money_compact(trade.get('liquidity'))}", muted, scale=2)

    bar_left, bar_top, bar_right, bar_bottom = 610, 180, 902, 380
    canvas.rect(bar_left, bar_top, bar_right, bar_bottom, (7, 11, 18))
    canvas.rect(bar_left, bar_top, bar_right, bar_bottom, grid, fill=False)
    mid = (bar_top + bar_bottom) // 2
    canvas.line(bar_left + 14, mid, bar_right - 14, mid, muted)
    magnitude = min(abs(pnl_pct) / 100, 1)
    bar_h = max(8, int((bar_bottom - bar_top - 34) * magnitude))
    if pnl_pct >= 0:
        canvas.rect(bar_left + 92, mid - bar_h, bar_right - 92, mid, color)
    else:
        canvas.rect(bar_left + 92, mid, bar_right - 92, mid + bar_h, color)
    canvas.text(650, 404, "SIMULATED", muted, scale=2)
    canvas.text(628, 438, "NOT FINANCIAL ADVICE", muted, scale=2)

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.write_png(output)
    return output


def render_daily_paper_card(
    summary: Dict,
    best: List[Dict],
    worst: List[Dict],
    recommendation: str,
    output_path: str,
    width: int = 1100,
    height: int = 680,
) -> Optional[Path]:
    bg = (8, 13, 23)
    panel = (12, 19, 32)
    grid = (35, 48, 69)
    green = (22, 199, 132)
    red = (248, 81, 73)
    text = (226, 232, 240)
    muted = (148, 163, 184)

    pnl_usd = _num(summary.get("live_pnl_usd"))
    balance = _num(summary.get("balance"))
    win_rate = _num(summary.get("win_rate_1h"))
    avg_1h = _num(summary.get("avg_1h"))
    pnl_color = green if pnl_usd >= 0 else red

    canvas = Canvas(width, height, bg)
    canvas.rect(0, 0, width - 1, height - 1, bg)
    canvas.rect(44, 42, width - 45, height - 43, panel)
    canvas.rect(44, 42, width - 45, height - 43, grid, fill=False)
    canvas.text(72, 72, "DAILY PAPER REPORT", muted, scale=2)
    canvas.text(72, 116, "REVIVAL DETECTOR", text, scale=4)

    canvas.text(72, 190, "EQUITY", muted, scale=2)
    canvas.text(72, 226, _money_compact(balance), text, scale=5)
    canvas.text(72, 302, f"{pnl_usd:+.2f} USD", pnl_color, scale=4)
    canvas.text(72, 362, f"WIN {win_rate:.0f}%  AVG {avg_1h:+.1f}%", text, scale=2)

    x2 = 610
    canvas.text(x2, 190, "BEST 1H", muted, scale=2)
    y = 226
    for trade in best[:3]:
        canvas.text(x2, y, f"{str(trade.get('symbol') or '???')[:8]} {_pct_signed(trade.get('pnl_1h'))}", green, scale=2)
        y += 38
    canvas.text(x2, 372, "WORST 1H", muted, scale=2)
    y = 408
    for trade in worst[:3]:
        canvas.text(x2, y, f"{str(trade.get('symbol') or '???')[:8]} {_pct_signed(trade.get('pnl_1h'))}", red, scale=2)
        y += 38

    canvas.text(72, 520, "RECOMMENDATION", muted, scale=2)
    cleaned = "".join(ch if ch.isalnum() or ch in " +-.$%:/()" else " " for ch in recommendation.upper())[:78]
    canvas.text(72, 556, cleaned, text, scale=2)

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.write_png(output)
    return output


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0


def _blend(a: Color, b: Color, ratio: float) -> Color:
    return tuple(int(a[i] * ratio + b[i] * (1 - ratio)) for i in range(3))


def _money(value) -> str:
    value = _num(value)
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:.0f}"


def _money_compact(value) -> str:
    value = _num(value)
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:.0f}"


def _price(value) -> str:
    value = _num(value)
    if value <= 0:
        return "LIMITED"
    if value < 0.01:
        return f"${value:.8f}"
    if value < 1:
        return f"${value:.4f}"
    return f"${value:.2f}"


def _pct(value) -> str:
    value = _num(value)
    return f"{value:.0f}%"


def _pct_signed(value) -> str:
    value = _num(value)
    return f"{value:+.1f}%"


FONT = {
    "A": ["01110", "10001", "10001", "11111", "10001", "10001", "10001"],
    "B": ["11110", "10001", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01111", "10000", "10000", "10000", "10000", "10000", "01111"],
    "D": ["11110", "10001", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01111", "10000", "10000", "10111", "10001", "10001", "01111"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["11111", "00100", "00100", "00100", "00100", "00100", "11111"],
    "J": ["00111", "00010", "00010", "00010", "10010", "10010", "01100"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "L": ["10000", "10000", "10000", "10000", "10000", "10000", "11111"],
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001", "10001"],
    "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "Q": ["01110", "10001", "10001", "10001", "10101", "10010", "01101"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "V": ["10001", "10001", "10001", "10001", "10001", "01010", "00100"],
    "W": ["10001", "10001", "10001", "10101", "10101", "11011", "10001"],
    "X": ["10001", "10001", "01010", "00100", "01010", "10001", "10001"],
    "Y": ["10001", "10001", "01010", "00100", "00100", "00100", "00100"],
    "Z": ["11111", "00001", "00010", "00100", "01000", "10000", "11111"],
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "10000", "11110", "00001", "00001", "11110"],
    "6": ["01110", "10000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00001", "01110"],
    "$": ["00100", "01111", "10100", "01110", "00101", "11110", "00100"],
    "%": ["11001", "11010", "00100", "01000", "10110", "00110", "00000"],
    "/": ["00001", "00010", "00010", "00100", "01000", "01000", "10000"],
    ".": ["00000", "00000", "00000", "00000", "00000", "01100", "01100"],
    "+": ["00000", "00100", "00100", "11111", "00100", "00100", "00000"],
    "-": ["00000", "00000", "00000", "11111", "00000", "00000", "00000"],
    ":": ["00000", "01100", "01100", "00000", "01100", "01100", "00000"],
    "?": ["01110", "10001", "00001", "00010", "00100", "00000", "00100"],
}
