#!/usr/bin/env python3
"""Local web dashboard for Revival Detector."""

import argparse
import json
import mimetypes
from pathlib import Path
from aiohttp import web


PROJECT_DIR = Path(__file__).resolve().parent
DATA_DIR = PROJECT_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
CHART_DIR = DATA_DIR / "charts"


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def token_ready(token):
    return bool(
        token.get("ath_available") is True
        and _num(token.get("ath_market_cap")) >= 100_000
        and _num(token.get("drop_from_ath")) >= 70
    )


def token_grade(token):
    return token.get("signal_grade") or "C"


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0


def _chart_path_for(address):
    safe = "".join(ch for ch in address if ch.isalnum())[:48] or "chart"
    for name in (f"{safe}_candles.png", f"{safe}.png"):
        path = CHART_DIR / name
        if path.exists():
            return name
    return None


async def index(_request):
    return web.Response(text=HTML, content_type="text/html")


async def api_state(_request):
    state = load_state()
    tokens = []
    for address, token in (state.get("monitored_tokens") or {}).items():
        item = dict(token)
        item["address"] = item.get("address") or address
        item["ready"] = token_ready(item)
        item["signal_grade"] = token_grade(item)
        chart_name = _chart_path_for(item["address"])
        item["local_chart_url"] = f"/charts/{chart_name}" if chart_name else ""
        tokens.append(item)

    tokens.sort(
        key=lambda item: (
            item.get("ready", False),
            {"A+": 4, "A": 3, "B": 2, "C": 1}.get(item.get("signal_grade"), 0),
            _num(item.get("revival_score")),
            _num(item.get("volume_24h")),
        ),
        reverse=True,
    )

    return web.json_response({
        "version": state.get("version"),
        "last_scan_at": state.get("last_scan_at"),
        "last_scan_found": state.get("last_scan_found", 0),
        "last_scan_ready": state.get("last_scan_ready", 0),
        "tokens": tokens,
        "alerts": state.get("alerts") or [],
    })


async def chart_file(request):
    name = request.match_info["name"]
    path = (CHART_DIR / name).resolve()
    if CHART_DIR.resolve() not in path.parents or not path.exists():
        raise web.HTTPNotFound()
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return web.FileResponse(path, headers={"Content-Type": content_type})


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Revival Detector</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #080d17;
      --panel: #0d1422;
      --panel-2: #111b2d;
      --line: #26354f;
      --text: #e5edf7;
      --muted: #93a4bb;
      --green: #16c784;
      --red: #f85149;
      --blue: #5c8dff;
      --amber: #f4b740;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px;
    }
    header {
      height: 64px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 22px;
      border-bottom: 1px solid var(--line);
      background: #0a101c;
      position: sticky;
      top: 0;
      z-index: 5;
    }
    h1 { font-size: 18px; margin: 0; letter-spacing: 0; }
    .meta { color: var(--muted); font-size: 12px; }
    .layout {
      display: grid;
      grid-template-columns: 1fr 390px;
      min-height: calc(100vh - 64px);
    }
    main { padding: 18px; min-width: 0; }
    aside {
      border-left: 1px solid var(--line);
      background: var(--panel);
      padding: 18px;
      min-width: 0;
    }
    .toolbar {
      display: flex;
      gap: 8px;
      align-items: center;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    input, select, button {
      height: 34px;
      border: 1px solid var(--line);
      background: var(--panel-2);
      color: var(--text);
      border-radius: 6px;
      padding: 0 10px;
      font: inherit;
    }
    input { min-width: 240px; }
    button { cursor: pointer; }
    button.active { border-color: var(--blue); color: white; }
    .stats {
      display: grid;
      grid-template-columns: repeat(4, minmax(120px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }
    .stat {
      border: 1px solid var(--line);
      background: var(--panel);
      border-radius: 8px;
      padding: 12px;
    }
    .stat b { display: block; font-size: 20px; margin-top: 4px; }
    table {
      width: 100%;
      border-collapse: collapse;
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      overflow: hidden;
    }
    th, td {
      padding: 9px 10px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      white-space: nowrap;
    }
    th {
      color: var(--muted);
      font-weight: 600;
      background: #0b1320;
      position: sticky;
      top: 64px;
      z-index: 2;
    }
    tr { cursor: pointer; }
    tr:hover { background: #132036; }
    .grade {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 30px;
      height: 22px;
      border-radius: 5px;
      font-weight: 700;
      background: #1b2a44;
    }
    .grade.ap, .grade.a { color: var(--green); }
    .grade.b { color: var(--amber); }
    .ready { color: var(--green); }
    .watch { color: var(--muted); }
    .num { font-variant-numeric: tabular-nums; }
    .detail-title {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 10px;
    }
    .detail-title h2 { margin: 0; font-size: 18px; }
    .chart {
      width: 100%;
      aspect-ratio: 5 / 3;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #090f1a;
      object-fit: contain;
      margin-bottom: 12px;
    }
    .kv {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-bottom: 12px;
    }
    .kv div {
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 8px;
      background: var(--panel-2);
    }
    .kv span { display: block; color: var(--muted); font-size: 12px; margin-bottom: 3px; }
    .links { display: flex; gap: 8px; flex-wrap: wrap; }
    a {
      color: var(--text);
      text-decoration: none;
      border: 1px solid var(--line);
      background: var(--panel-2);
      border-radius: 6px;
      padding: 8px 10px;
    }
    .alerts {
      margin-top: 18px;
      border-top: 1px solid var(--line);
      padding-top: 14px;
    }
    .alert-item {
      padding: 8px 0;
      border-bottom: 1px solid var(--line);
      color: var(--muted);
    }
    @media (max-width: 980px) {
      .layout { grid-template-columns: 1fr; }
      aside { border-left: 0; border-top: 1px solid var(--line); }
      .stats { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
      th:nth-child(5), td:nth-child(5), th:nth-child(6), td:nth-child(6) { display: none; }
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Revival Detector</h1>
      <div class="meta" id="meta">Loading...</div>
    </div>
    <button id="refresh">Refresh</button>
  </header>
  <div class="layout">
    <main>
      <section class="stats">
        <div class="stat">Watchlist <b id="statTokens">0</b></div>
        <div class="stat">Ready <b id="statReady">0</b></div>
        <div class="stat">A/A+ <b id="statA">0</b></div>
        <div class="stat">Alerts <b id="statAlerts">0</b></div>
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
        <button id="clearFilters">Clear</button>
      </section>
      <table>
        <thead>
          <tr>
            <th>Token</th>
            <th>Grade</th>
            <th>Status</th>
            <th>Score</th>
            <th>ATH MC</th>
            <th>Drop</th>
            <th>Vol 24h</th>
            <th>B/S</th>
          </tr>
        </thead>
        <tbody id="rows"></tbody>
      </table>
    </main>
    <aside>
      <div id="detail"></div>
      <section class="alerts">
        <h2>Recent Alerts</h2>
        <div id="alerts"></div>
      </section>
    </aside>
  </div>

  <script>
    let state = { tokens: [], alerts: [] };
    let selected = null;
    let readyOnly = false;

    const $ = id => document.getElementById(id);
    const money = n => {
      n = Number(n || 0);
      if (!n) return 'limited';
      if (n >= 1_000_000) return '$' + (n / 1_000_000).toFixed(1) + 'M';
      if (n >= 1_000) return '$' + Math.round(n / 1_000) + 'K';
      return '$' + n.toFixed(0);
    };
    const pct = n => Number(n || 0) ? Number(n).toFixed(1) + '%' : 'limited';
    const shortAddr = a => a ? a.slice(0, 5) + '...' + a.slice(-4) : '';
    const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

    async function load() {
      const res = await fetch('/api/state', { cache: 'no-store' });
      state = await res.json();
      selected = selected || state.tokens[0]?.address;
      render();
    }

    function filteredTokens() {
      const q = $('search').value.trim().toLowerCase();
      const grade = $('grade').value;
      return state.tokens.filter(t => {
        if (readyOnly && !t.ready) return false;
        if (grade && t.signal_grade !== grade) return false;
        if (q) {
          const hay = [t.symbol, t.name, t.address].join(' ').toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
    }

    function render() {
      $('meta').textContent = `${state.version || ''} · last scan ${state.last_scan_at || 'not yet'}`;
      $('statTokens').textContent = state.tokens.length;
      $('statReady').textContent = state.tokens.filter(t => t.ready).length;
      $('statA').textContent = state.tokens.filter(t => t.signal_grade === 'A+' || t.signal_grade === 'A').length;
      $('statAlerts').textContent = state.alerts.length;

      const rows = filteredTokens();
      $('rows').innerHTML = rows.map(t => `
        <tr data-address="${esc(t.address)}">
          <td><b>${esc(t.symbol || '???')}</b><br><span class="meta">${esc(t.name || 'Unknown')} · ${shortAddr(t.address)}</span></td>
          <td><span class="grade ${String(t.signal_grade).toLowerCase().replace('+','p')}">${esc(t.signal_grade)}</span></td>
          <td class="${t.ready ? 'ready' : 'watch'}">${t.ready ? 'ready' : 'watch'}</td>
          <td class="num">${Number(t.revival_score || 0).toFixed(0)}</td>
          <td class="num">${money(t.ath_market_cap)}</td>
          <td class="num">${pct(t.drop_from_ath)}</td>
          <td class="num">${money(t.volume_24h)}</td>
          <td class="num">${Number(t.buys_24h || 0).toFixed(0)}/${Number(t.sells_24h || 0).toFixed(0)}</td>
        </tr>
      `).join('');
      document.querySelectorAll('tr[data-address]').forEach(row => {
        row.onclick = () => { selected = row.dataset.address; renderDetail(); };
      });
      renderDetail();
      renderAlerts();
    }

    function renderDetail() {
      const t = state.tokens.find(x => x.address === selected) || state.tokens[0];
      if (!t) {
        $('detail').innerHTML = '<div class="meta">No tokens yet. Run /scan in Telegram.</div>';
        return;
      }
      selected = t.address;
      const chart = t.local_chart_url
        ? `<img class="chart" src="${esc(t.local_chart_url)}?v=${Date.now()}" alt="chart" />`
        : `<div class="chart"></div>`;
      $('detail').innerHTML = `
        <div class="detail-title">
          <h2>${esc(t.symbol || '???')} <span class="grade ${String(t.signal_grade).toLowerCase().replace('+','p')}">${esc(t.signal_grade)}</span></h2>
          <span class="${t.ready ? 'ready' : 'watch'}">${t.ready ? 'ready' : 'watch'}</span>
        </div>
        ${chart}
        <div class="kv">
          <div><span>ATH MC</span>${money(t.ath_market_cap)}</div>
          <div><span>Drop</span>${pct(t.drop_from_ath)}</div>
          <div><span>Volume 24h</span>${money(t.volume_24h)}</div>
          <div><span>Liquidity</span>${money(t.liquidity)}</div>
          <div><span>Score</span>${Number(t.revival_score || 0).toFixed(0)}/100</div>
          <div><span>Buys/Sells</span>${Number(t.buys_24h || 0).toFixed(0)}/${Number(t.sells_24h || 0).toFixed(0)}</div>
        </div>
        <p class="meta">${esc(t.name || '')}</p>
        <p class="meta">${esc(t.address || '')}</p>
        <div class="links">
          ${t.url ? `<a href="${esc(t.url)}" target="_blank">Chart</a>` : ''}
          <a href="https://pump.fun/${esc(t.address)}" target="_blank">Buy</a>
          <a href="https://solscan.io/token/${esc(t.address)}" target="_blank">Solscan</a>
        </div>
      `;
    }

    function renderAlerts() {
      $('alerts').innerHTML = state.alerts.slice(0, 12).map(a => `
        <div class="alert-item">
          <b>${esc(a.symbol || '???')}</b> · score ${Number(a.revival_score || 0).toFixed(0)}
          <br>${money(a.volume_24h)} · ${esc(a.alert_time || '')}
        </div>
      `).join('') || '<div class="meta">No alerts yet</div>';
    }

    $('refresh').onclick = load;
    $('search').oninput = render;
    $('grade').onchange = render;
    $('onlyReady').onclick = () => {
      readyOnly = !readyOnly;
      $('onlyReady').classList.toggle('active', readyOnly);
      render();
    };
    $('clearFilters').onclick = () => {
      $('search').value = '';
      $('grade').value = '';
      readyOnly = false;
      $('onlyReady').classList.remove('active');
      render();
    };

    load();
    setInterval(load, 15000);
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
    app.router.add_get("/charts/{name}", chart_file)
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
