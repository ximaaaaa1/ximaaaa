# Deploy on Render Free

This project is ready for Render Blueprint deploy.

## Steps

1. Push this repository to GitHub.
2. Open Render Dashboard.
3. Choose **New > Blueprint**.
4. Connect the GitHub repo.
5. Render will read `render.yaml`.
6. Set secret environment variables:
   - `TELEGRAM_BOT_TOKEN`
   - `BIRDEYE_API_KEY`
7. Deploy.

The service starts both in one web process:

- Telegram webhook bot: `render_web.py` + handlers from `main.py`
- Web dashboard: routes from `dashboard.py`

Render provides `RENDER_EXTERNAL_URL`; `render_start.sh` uses it as `DASHBOARD_URL`, so `/dashboard` opens the hosted HTTPS dashboard.
`render_web.py` also registers Telegram webhook at `/telegram-webhook/<secret>`, so the hosted bot does not use polling.

## Free Plan Notes

Render Free can sleep after inactivity. If that becomes a problem, move the same config to a paid Render instance or a small VPS.
