#!/usr/bin/env python3
"""Export helpers for Revival Detector."""

import csv
import json
from pathlib import Path
from typing import Dict


EXPORT_FIELDS = [
    "address",
    "name",
    "symbol",
    "signal_grade",
    "revival_score",
    "alert_ready",
    "ath_market_cap",
    "drop_from_ath",
    "price",
    "volume_24h",
    "liquidity",
    "buys_24h",
    "sells_24h",
    "buy_sell_ratio",
    "url",
]


def export_watchlist(tokens: Dict[str, Dict], output_dir: Path, fmt: str = "csv") -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    fmt = fmt.lower()
    if fmt == "json":
        path = output_dir / "watchlist.json"
        path.write_text(json.dumps(tokens, indent=2, sort_keys=True, default=str))
        return path

    path = output_dir / "watchlist.csv"
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=EXPORT_FIELDS)
        writer.writeheader()
        for address, token in tokens.items():
            row = {field: token.get(field) for field in EXPORT_FIELDS}
            row["address"] = token.get("address") or address
            writer.writerow(row)
    return path
